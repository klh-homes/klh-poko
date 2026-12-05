use std::path::Path;

use anyhow::{Context, Result, ensure};
use ort::{session::Session, value::TensorRef};

use crate::protocol::MicFrame;

pub const DEFAULT_MODEL: &str = "hey_jarvis_v0.1.onnx";

// The three openWakeWord model inputs are PCM, 76 mel frames and 16 embeddings.
pub struct WakeDetector {
    mel: Session,
    embedding: Session,
    classifier: Session,
    audio: Vec<f32>,
    mel_history: [f32; 76 * 32],
    features: [f32; 16 * 96],
    new_samples: usize,
    windows: usize,
}

fn load(path: &Path) -> Result<Session> {
    Ok(Session::builder()?
        .with_intra_threads(1)
        .map_err(|e| anyhow::anyhow!("{e}"))?
        .with_inter_threads(1)
        .map_err(|e| anyhow::anyhow!("{e}"))?
        .commit_from_file(path)
        .with_context(|| format!("loading ONNX model {}", path.display()))?)
}

fn run(model: &mut Session, shape: &[usize], data: &[f32]) -> Result<Vec<f32>> {
    let input = TensorRef::from_array_view((shape, data))?;
    let output = model.run(ort::inputs![input])?;
    Ok(output[0].try_extract_tensor::<f32>()?.1.to_vec())
}

fn append(history: &mut [f32], update: &[f32]) -> Result<()> {
    ensure!(
        !update.is_empty() && update.len() <= history.len(),
        "unexpected model output length"
    );
    history.copy_within(update.len().., 0);
    let start = history.len() - update.len();
    history[start..].copy_from_slice(update);
    Ok(())
}

impl WakeDetector {
    pub fn load(dir: &Path, classifier: &Path) -> Result<Self> {
        let mut detector = Self {
            mel: load(&dir.join("melspectrogram.onnx"))?,
            embedding: load(&dir.join("embedding_model.onnx"))?,
            classifier: load(classifier)?,
            audio: Vec::with_capacity(1760),
            mel_history: [1.; 76 * 32],
            features: [0.; 16 * 96],
            new_samples: 0,
            windows: 0,
        };
        detector
            .reset()
            .with_context(|| format!("initializing wake classifier {}", classifier.display()))?;
        Ok(detector)
    }

    pub fn reset(&mut self) -> Result<()> {
        // Prime history with quiet PCM through the same streaming path, avoiding a
        // large batch/allocator arena just to seed the first classifier windows.
        self.audio.clear();
        self.new_samples = 0;
        self.mel_history.fill(1.);
        self.features.fill(0.);
        self.windows = 0;
        let silence = MicFrame([0; 320]);
        for _ in 0..(26 * 4) {
            self.score(&silence)?;
        }
        // openWakeWord seeds the embedding history separately. Its streaming
        // mel history starts at ones, with no preceding PCM on the first hop.
        self.audio.clear();
        self.mel_history.fill(1.);
        self.windows = 0;
        Ok(())
    }

    pub fn score(&mut self, frame: &MicFrame) -> Result<Option<f32>> {
        self.audio.extend(frame.0.iter().map(|&s| f32::from(s)));
        self.new_samples += 320;
        if self.new_samples < 1280 {
            return Ok(None);
        }
        self.new_samples = 0;
        let mut mel = run(&mut self.mel, &[1, self.audio.len()], &self.audio)?;
        // Keep 30 ms of overlap for the next 80 ms hop.
        self.audio.drain(..self.audio.len() - 480);
        for v in &mut mel {
            *v = *v / 10.0 + 2.0;
        }
        append(&mut self.mel_history, &mel)?;
        let embedding = run(&mut self.embedding, &[1, 76, 32, 1], &self.mel_history)?;
        ensure!(embedding.len() == 96, "invalid embedding dimension");
        append(&mut self.features, &embedding)?;
        let result = run(&mut self.classifier, &[1, 16, 96], &self.features)?;
        let [score] = result.as_slice() else {
            anyhow::bail!("wake classifier must return a single probability");
        };
        ensure!(
            (0.0..=1.0).contains(score),
            "invalid wake classifier probability"
        );
        self.windows = self.windows.saturating_add(1);
        Ok(Some(if self.windows <= 5 { 0. } else { *score }))
    }
}
