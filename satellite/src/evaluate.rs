use anyhow::{Context, Result, ensure};
use serde::{Deserialize, Serialize};
use std::{
    fs::File,
    io::{self, BufReader},
    path::{Path, PathBuf},
};

use crate::{parse_threshold, recording, wake::WakeDetector};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Manifest {
    #[serde(default)]
    positive: Vec<PathBuf>,
    #[serde(default)]
    negative: Vec<PathBuf>,
}

#[derive(Serialize)]
struct BackgroundTriggers {
    clip: PathBuf,
    offsets_ms: Vec<u64>,
}

#[derive(Serialize)]
struct ResultRow {
    threshold: f32,
    hits: usize,
    misses: usize,
    false_wakes: u64,
    false_wakes_per_hour: Option<f64>,
    missed_clips: Vec<PathBuf>,
    background_triggers: Vec<BackgroundTriggers>,
}

#[derive(Serialize)]
struct Report<'a> {
    model: &'a Path,
    positive_clips: usize,
    negative_clips: usize,
    background_seconds: f64,
    results: Vec<ResultRow>,
}

// Above-threshold scores less than or equal to one second apart belong to
// the same wake episode. Inference runs every four 20 ms capture frames.
const REARM_FRAMES: u64 = 50;
const SAMPLE_RATE: f64 = 16_000.0;

#[derive(Default)]
struct Episodes {
    starts: Vec<u64>,
    last_above: Option<u64>,
}

impl Episodes {
    fn observe(&mut self, frame: u64, score: f32, threshold: f32) {
        if score >= threshold {
            if self
                .last_above
                .is_none_or(|last| frame - last > REARM_FRAMES)
            {
                self.starts.push(frame);
            }
            self.last_above = Some(frame);
        }
    }
}

fn evaluate_clip(
    detector: &mut WakeDetector,
    file: &Path,
    thresholds: &[f32],
) -> Result<(u32, Vec<Episodes>)> {
    let (samples, frames) = recording(file)?;
    ensure!(samples > 0, "empty recording");
    detector.reset()?;
    let mut episodes: Vec<_> = thresholds.iter().map(|_| Episodes::default()).collect();
    for (frame, pcm) in frames.enumerate() {
        if let Some(score) = detector.score(&pcm?)? {
            for (events, &threshold) in episodes.iter_mut().zip(thresholds) {
                events.observe(frame as u64, score, threshold);
            }
        }
    }
    Ok((samples, episodes))
}

pub fn run(detector: &mut WakeDetector, model: &Path, manifest: &Path, list: &str) -> Result<()> {
    let mut thresholds = list
        .split(',')
        .map(parse_threshold)
        .collect::<Result<Vec<_>>>()?;
    thresholds.sort_by(f32::total_cmp);
    thresholds.dedup();
    let file = File::open(manifest).with_context(|| format!("opening {}", manifest.display()))?;
    let manifest_dir = manifest.parent().unwrap_or(Path::new("."));
    let clips: Manifest =
        serde_json::from_reader(BufReader::new(file)).context("reading evaluation manifest")?;
    ensure!(
        !clips.positive.is_empty() || !clips.negative.is_empty(),
        "manifest has no recordings"
    );

    let mut results: Vec<_> = thresholds
        .iter()
        .map(|&threshold| ResultRow {
            threshold,
            hits: 0,
            misses: 0,
            false_wakes: 0,
            false_wakes_per_hour: None,
            missed_clips: Vec::new(),
            background_triggers: Vec::new(),
        })
        .collect();
    let mut negative_samples = 0u64;
    for (positive, paths) in [(true, &clips.positive), (false, &clips.negative)] {
        for clip in paths {
            let path = manifest_dir.join(clip);
            let (samples, episodes) = evaluate_clip(detector, &path, &thresholds)
                .with_context(|| format!("evaluating {}", path.display()))?;
            if !positive {
                negative_samples += u64::from(samples);
            }
            for (row, events) in results.iter_mut().zip(episodes) {
                if positive {
                    if events.starts.is_empty() {
                        row.misses += 1;
                        row.missed_clips.push(clip.clone());
                    } else {
                        row.hits += 1;
                    }
                } else if !events.starts.is_empty() {
                    row.false_wakes += events.starts.len() as u64;
                    let offsets_ms = events
                        .starts
                        .into_iter()
                        .map(|frame| ((frame + 1) * 320).min(u64::from(samples)) / 16)
                        .collect();
                    row.background_triggers.push(BackgroundTriggers {
                        clip: clip.clone(),
                        offsets_ms,
                    });
                }
            }
        }
    }

    let background_seconds = negative_samples as f64 / SAMPLE_RATE;
    if negative_samples > 0 {
        for row in &mut results {
            row.false_wakes_per_hour = Some(row.false_wakes as f64 * 3600.0 / background_seconds);
        }
    }
    let report = Report {
        model,
        positive_clips: clips.positive.len(),
        negative_clips: clips.negative.len(),
        background_seconds,
        results,
    };
    serde_json::to_writer_pretty(io::stdout().lock(), &report)?;
    println!();
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn count_wake_episodes_per_threshold_and_rearm_after_quiet() {
        let mut sensitive = Episodes::default();
        let mut strict = Episodes::default();
        for (frame, score) in [(4, 0.5), (8, 0.8), (12, 0.7), (56, 0.51), (108, 0.8)] {
            sensitive.observe(frame, score, 0.5);
            strict.observe(frame, score, 0.75);
        }
        assert_eq!(sensitive.starts, [4, 108]);
        assert_eq!(strict.starts, [8, 108]);
    }
}
