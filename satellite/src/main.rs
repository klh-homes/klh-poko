mod audio;
mod evaluate;
mod protocol;
mod session;
mod signature;
mod timers;
mod wake;

use anyhow::{Context, Result, bail, ensure};
use audio::Speakerphone;
use protocol::MicFrame;
use session::Session;
use std::{
    env,
    path::{Path, PathBuf},
    time::Duration,
};
use tokio::{
    sync::{mpsc, watch},
    time::{sleep, timeout},
};
use tokio_tungstenite::{
    connect_async,
    tungstenite::{client::IntoClientRequest, http::HeaderValue},
};
use wake::{DEFAULT_MODEL, WakeDetector};

fn recording(path: &Path) -> Result<(u32, impl Iterator<Item = Result<MicFrame>>)> {
    let reader =
        hound::WavReader::open(path).with_context(|| format!("opening {}", path.display()))?;
    let spec = reader.spec();
    ensure!(
        (spec.channels, spec.sample_rate, spec.bits_per_sample) == (1, 16000, 16)
            && spec.sample_format == hound::SampleFormat::Int,
        "expected a mono 16 kHz PCM16 recording"
    );
    let sample_count = reader.duration();
    let mut samples = reader.into_samples::<i16>();
    let frames = std::iter::from_fn(move || {
        let mut frame = [0; 320];
        for (index, sample) in frame.iter_mut().enumerate() {
            match samples.next() {
                Some(Ok(value)) => *sample = value,
                Some(Err(error)) => return Some(Err(error.into())),
                None if index == 0 => return None,
                None => break,
            }
        }
        Some(Ok(MicFrame(frame)))
    });
    Ok((sample_count, frames))
}

fn parse_threshold(value: &str) -> Result<f32> {
    let threshold: f32 = value.trim().parse().context("invalid wake threshold")?;
    ensure!(
        threshold > 0. && threshold < 1.,
        "wake threshold must be between zero and one"
    );
    Ok(threshold)
}

#[tokio::main(flavor = "current_thread")]
async fn main() -> Result<()> {
    let args: Vec<_> = env::args().skip(1).collect();
    if args == ["--devices"] {
        return audio::devices();
    }
    let assets =
        PathBuf::from(env::var_os("POKO_ASSET_DIR").unwrap_or_else(|| "/opt/poko/assets".into()));
    let model = assets.join(env::var_os("POKO_WAKE_MODEL").unwrap_or_else(|| DEFAULT_MODEL.into()));
    let mut detector = WakeDetector::load(&assets, &model)?;
    let default_threshold = env::var("POKO_WAKE_THRESHOLD").unwrap_or_else(|_| "0.5".into());
    match args.as_slice() {
        [flag, manifest] if flag == "--evaluate" => {
            return evaluate::run(
                &mut detector,
                &model,
                Path::new(manifest),
                &default_threshold,
            );
        }
        [flag, manifest, option, thresholds]
            if flag == "--evaluate" && option == "--thresholds" =>
        {
            return evaluate::run(&mut detector, &model, Path::new(manifest), thresholds);
        }
        _ => {}
    }
    let threshold = parse_threshold(&default_threshold)?;
    if let [flag, file] = args.as_slice() {
        ensure!(
            flag == "--replay",
            "expected --replay FILE or --evaluate MANIFEST"
        );
        let (_, frames) = recording(Path::new(file))?;
        for (i, frame) in frames.enumerate() {
            if let Some(score) = detector.score(&frame?)?.filter(|s| *s >= threshold) {
                println!("wake frame={} confidence={score:.4}", i + 1);
                return Ok(());
            }
        }
        bail!("no wake detected");
    }
    ensure!(
        args.is_empty(),
        "expected --devices, --replay FILE or --evaluate MANIFEST [--thresholds LIST]"
    );
    let url = env::var("POKO_WS_URL")?;
    let request = url.as_str().into_client_request()?;
    let mut bearer =
        HeaderValue::from_str(&format!("Bearer {}", env::var("POKO_SATELLITE_TOKEN")?))?;
    bearer.set_sensitive(true);
    let name = env::var("POKO_SATELLITE_ID")
        .or_else(|_| env::var("HOSTNAME"))
        .context("missing satellite ID")?;
    // Keep the output stream and its local alarm clock alive through reconnects.
    let (mic_tx, mut mic) = mpsc::channel(50);
    let (ack_tx, mut acks) = watch::channel(audio::Ack::default());
    let mut speaker = Speakerphone::open(mic_tx, ack_tx)?;
    loop {
        let mut req = request.clone();
        req.headers_mut().insert("authorization", bearer.clone());
        let result: Result<()> = async {
            let (mut ws, _) = timeout(Duration::from_secs(10), connect_async(req)).await??;
            detector.reset()?;
            while mic.try_recv().is_ok() {}
            acks.borrow_and_update();
            let result = Session {
                name: &name,
                detector: &mut detector,
                threshold,
                assets: &assets,
            }
            .run(&mut ws, &mut speaker, &mut mic, &mut acks)
            .await;
            speaker.reset_connection()?;
            result
        }
        .await;
        if let Err(err) = result {
            eprintln!("satellite disconnected: {err}");
        }
        sleep(Duration::from_secs(1)).await;
    }
}
