use serde_json::{Value, json};
use std::{
    fs,
    path::PathBuf,
    process::Command,
    time::{SystemTime, UNIX_EPOCH},
};

#[test]
fn evaluate_mounted_classifier_and_labelled_recordings_offline() {
    let unique = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_nanos();
    let dir = std::env::temp_dir().join(format!("wake-eval-{}-{unique}", std::process::id()));
    fs::create_dir(&dir).unwrap();
    let asset_dir = std::env::var_os("POKO_ASSET_DIR")
        .map(PathBuf::from)
        .unwrap_or_else(|| "/opt/poko/assets".into());
    fs::copy(
        asset_dir.join("hey_jarvis_v0.1.onnx"),
        dir.join("custom.onnx"),
    )
    .unwrap();
    let fixture = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../tests/fixtures/satellite/hey-jarvis-command.wav");
    fs::copy(&fixture, dir.join("wake.wav")).unwrap();
    let reader = hound::WavReader::open(fixture).unwrap();
    let spec = reader.spec();
    let pcm = reader
        .into_samples::<i16>()
        .collect::<Result<Vec<_>, _>>()
        .unwrap();
    let mut background = hound::WavWriter::create(dir.join("background.wav"), spec).unwrap();
    // Two deliberately misplaced wake words test false events in one long
    // recording; the final partial frame must use its exact duration.
    for sample in pcm
        .iter()
        .copied()
        .chain([0; 32_000])
        .chain(pcm.iter().copied())
        .chain([0; 7])
    {
        background.write_sample(sample).unwrap();
    }
    background.finalize().unwrap();
    let samples = 2 * pcm.len() + 32_007;
    let execute = |manifest: Value| {
        fs::write(dir.join("set.json"), manifest.to_string()).unwrap();
        Command::new(env!("CARGO_BIN_EXE_klh-poko-satellite"))
            .env("POKO_WAKE_MODEL", dir.join("custom.onnx"))
            .env_remove("POKO_WS_URL")
            .env_remove("POKO_SATELLITE_TOKEN")
            .args([
                "--evaluate",
                dir.join("set.json").to_str().unwrap(),
                "--thresholds",
                "0.5,0.999999,0.5",
            ])
            .output()
            .unwrap()
    };
    let output = execute(json!({"positive":["wake.wav","wake.wav"],"negative":["background.wav"]}));
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let report: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(report["model"], dir.join("custom.onnx").to_str().unwrap());
    assert_eq!(report["positive_clips"], 2);
    assert_eq!(report["results"].as_array().unwrap().len(), 2);
    assert_eq!(report["results"][0]["hits"], 2);
    assert_eq!(report["results"][0]["misses"], 0);
    assert_eq!(report["results"][0]["false_wakes"], 2);
    let triggers = &report["results"][0]["background_triggers"];
    assert_eq!(triggers.as_array().unwrap().len(), 1);
    assert_eq!(triggers[0]["clip"], "background.wav");
    let offsets = triggers[0]["offsets_ms"].as_array().unwrap();
    assert_eq!(offsets.len(), 2);
    assert_eq!(offsets[0], 1840);
    let second_expected = (pcm.len() + 32_000) as u64 / 16 + 1840;
    assert!(offsets[1].as_u64().unwrap().abs_diff(second_expected) <= 160);
    assert_eq!(report["results"][0]["missed_clips"], json!([]));
    assert_eq!(
        report["results"][1]["missed_clips"],
        json!(["wake.wav", "wake.wav"])
    );
    assert_eq!(report["results"][1]["background_triggers"], json!([]));
    let secs = samples as f64 / 16000.0;
    assert!((report["background_seconds"].as_f64().unwrap() - secs).abs() < 1e-8);
    assert!(
        (report["results"][0]["false_wakes_per_hour"]
            .as_f64()
            .unwrap()
            - 7200.0 / secs)
            .abs()
            < 1e-8
    );
    assert_eq!(report["results"][1]["misses"], 2);
    assert_eq!(report["results"][1]["false_wakes"], 0);

    let positives_only = execute(json!({"positive":["wake.wav"]}));
    assert!(positives_only.status.success());
    let report: Value = serde_json::from_slice(&positives_only.stdout).unwrap();
    assert!(report["results"][0]["false_wakes_per_hour"].is_null());
    let missing = execute(json!({"positive":["missing.wav"]}));
    assert!(!missing.status.success() && missing.stdout.is_empty());
    assert!(String::from_utf8_lossy(&missing.stderr).contains("missing.wav"));
    fs::remove_dir_all(dir).unwrap();
}
