use anyhow::{Result, ensure};
use futures_util::{SinkExt, StreamExt};
use std::{collections::VecDeque, path::Path};
use tokio::{
    io::{AsyncRead, AsyncWrite},
    sync::{mpsc, watch},
};
use tokio_tungstenite::{WebSocketStream, tungstenite::Message};
use webrtc_vad::{SampleRate, Vad, VadMode};

use crate::{
    audio::{Ack, CapturedFrame, Output},
    protocol::{ClientEvent, ServerEvent, SpeakerFrame},
    signature::SignatureHistory,
    wake::WakeDetector,
};

#[derive(PartialEq)]
enum Mode {
    Standby,
    Connecting,
    Awake,
    Closing,
}

pub struct Session<'a> {
    pub name: &'a str,
    pub detector: &'a mut WakeDetector,
    pub threshold: f32,
    pub assets: &'a Path,
}

impl Session<'_> {
    pub async fn run<S: AsyncRead + AsyncWrite + Unpin>(
        &mut self,
        socket: &mut WebSocketStream<S>,
        speaker: &mut impl Output,
        mic: &mut mpsc::Receiver<CapturedFrame>,
        acks: &mut watch::Receiver<Ack>,
    ) -> Result<()> {
        let mut mode = Mode::Standby;
        let mut buffer = VecDeque::new();
        let mut signature = SignatureHistory::new();
        let mut epoch = 0;
        let mut seq = 0_u32;
        let mut waiting_flush = false;
        let mut speech_frames = 0;
        let mut vad = Vad::new_with_rate_and_mode(SampleRate::Rate16kHz, VadMode::VeryAggressive);
        send(
            socket,
            ClientEvent::Hello {
                satellite_id: self.name,
                mode: "standby",
                local_timers: true,
            },
        )
        .await?;
        loop {
            tokio::select! {
                frame = mic.recv() => {
                    let Some(CapturedFrame { pcm: frame, interrupted }) = frame else { break };
                    if speaker.ringing() {
                        signature.clear();
                        buffer.clear();
                        continue;
                    }
                    match mode {
                        Mode::Standby => {
                            if speaker.status().0 {
                                signature.clear();
                                continue;
                            }
                            if interrupted {
                                signature.clear();
                            } else {
                                signature.push(&frame);
                            }
                            let score = self.detector.score(&frame)?;
                            if buffer.len() == 12 {
                                buffer.pop_front();
                            }
                            buffer.push_back(frame);
                            if let Some(confidence) = score.filter(|s| *s >= self.threshold) {
                                mode = Mode::Connecting;
                                send(socket, ClientEvent::WakeDetected {
                                    confidence,
                                    signature: signature.take(),
                                }).await?;
                            }
                        }
                        Mode::Connecting => {
                            ensure!(
                                buffer.len() < 500,
                                "Live wake handshake exceeded 10 seconds of buffered audio"
                            );
                            buffer.push_back(frame);
                        }
                        Mode::Awake => {
                            let (playing, pos) = speaker.status();
                            if playing && !waiting_flush && vad.is_voice_segment(&frame.0).unwrap_or(false) {
                                speech_frames += 1;
                                if speech_frames >= 3 {
                                    waiting_flush = true;
                                    speaker.flush(epoch)?;
                                    send(
                                        socket,
                                        ClientEvent::BargeIn {
                                            played_sample_pos: pos,
                                        },
                                    )
                                    .await?;
                                }
                            } else {
                                speech_frames = 0;
                            }
                            socket
                                .send(Message::Binary(frame.encode(epoch, seq).into()))
                                .await?;
                            seq = seq.wrapping_add(1);
                        }
                        Mode::Closing => {}
                    }
                }
                packet = socket.next() => {
                    let Some(msg) = packet else { break };
                    match msg? {
                        Message::Close(_) => break,
                        Message::Ping(_) => socket.flush().await?,
                        Message::Binary(data) => {
                            let frame = SpeakerFrame::decode(&data)?;
                            if mode == Mode::Awake && !waiting_flush && frame.epoch == epoch {
                                speaker.enqueue(frame)?;
                            }
                        }
                        Message::Text(text) => match serde_json::from_str::<ServerEvent>(&text)? {
                            ServerEvent::TimerSchedule { token, timers } => {
                                let armed = speaker.schedule(&timers);
                                if !token.is_empty() {
                                    send(socket, ClientEvent::TimerAck { token, armed }).await?;
                                }
                            }
                            ServerEvent::WakeSuppressed => {
                                if mode == Mode::Connecting {
                                    buffer.clear();
                                    // Frames still in the capture queue also belong to the
                                    // discarded candidate. Never feed them back into detection.
                                    while mic.try_recv().is_ok() {}
                                    self.detector.reset()?;
                                    mode = Mode::Standby;
                                }
                            }
                            ServerEvent::Flush { stream_epoch } => {
                                epoch = stream_epoch;
                                speaker.flush(epoch)?;
                                waiting_flush = false;
                                speech_frames = 0;
                            }
                            ServerEvent::State {
                                awake: true,
                                stream_epoch,
                            } => {
                                epoch = stream_epoch;
                                mode = Mode::Awake;
                                while let Some(frame) = buffer.pop_front() {
                                    socket
                                        .send(Message::Binary(frame.encode(epoch, seq).into()))
                                        .await?;
                                    seq = seq.wrapping_add(1);
                                }
                            }
                            ServerEvent::State { awake: false, .. } => {
                                if mode == Mode::Awake {
                                    mode = Mode::Closing;
                                }
                            }
                            ServerEvent::SleepNotice { pending_tasks } => {
                                mode = Mode::Standby;
                                buffer.clear();
                                signature.clear();
                                self.detector.reset()?;
                                let clip = if pending_tasks {
                                    "sleep-busy.wav"
                                } else {
                                    "sleep.wav"
                                };
                                speaker.farewell(&self.assets.join(clip))?;
                            }
                            ServerEvent::Other => {}
                        },
                        _ => {}
                    }
                }
                change = acks.changed() => {
                    if change.is_err() {
                        break;
                    }
                    let ack = *acks.borrow_and_update();
                    if mode == Mode::Awake && ack.epoch == epoch {
                        send(
                            socket,
                            ClientEvent::PlaybackAck {
                                stream_epoch: epoch,
                                played_sample_pos: ack.played,
                                playback_active: ack.active,
                            },
                        )
                        .await?;
                    }
                }
            }
        }
        Ok(())
    }
}

async fn send<S: AsyncRead + AsyncWrite + Unpin>(
    ws: &mut WebSocketStream<S>,
    event: ClientEvent<'_>,
) -> Result<()> {
    ws.send(Message::Text(serde_json::to_string(&event)?.into()))
        .await?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{protocol::MicFrame, recording};
    use serde_json::{Value, json};
    use std::{path::PathBuf, time::Duration};
    use tokio::{
        io::{DuplexStream, duplex},
        time::timeout,
    };
    use tokio_tungstenite::tungstenite::protocol::Role;

    #[derive(Default)]
    struct TestSpeaker {
        prompts: Vec<PathBuf>,
        deadlines: Vec<u64>,
        audio: Vec<SpeakerFrame>,
        epochs: Vec<u32>,
    }
    impl Output for TestSpeaker {
        fn ringing(&self) -> bool {
            false
        }
        fn schedule(&mut self, timers: &[crate::timers::ScheduledTimer]) -> bool {
            self.deadlines = timers.iter().map(|t| t.remaining_ms).collect();
            true
        }
        fn enqueue(&mut self, frame: SpeakerFrame) -> Result<()> {
            self.audio.push(frame);
            Ok(())
        }
        fn flush(&mut self, epoch: u32) -> Result<()> {
            self.epochs.push(epoch);
            Ok(())
        }
        fn status(&self) -> (bool, u64) {
            (false, 0)
        }
        fn farewell(&mut self, path: &Path) -> Result<()> {
            self.prompts.push(path.into());
            Ok(())
        }
    }
    async fn event(ws: &mut WebSocketStream<DuplexStream>) -> Value {
        let text = ws.next().await.unwrap().unwrap().into_text().unwrap();
        serde_json::from_str(&text).unwrap()
    }
    async fn reply(ws: &mut WebSocketStream<DuplexStream>, data: Value) {
        ws.send(Message::Text(data.to_string().into()))
            .await
            .unwrap();
    }

    async fn fence(ws: &mut WebSocketStream<DuplexStream>) {
        ws.send(Message::Ping(vec![1].into())).await.unwrap();
        assert!(matches!(
            ws.next().await.unwrap().unwrap(),
            Message::Pong(_)
        ));
    }

    fn captured(frame: &MicFrame) -> CapturedFrame {
        CapturedFrame {
            pcm: frame.clone(),
            interrupted: false,
        }
    }

    async fn recorded_wake(
        peer: &mut WebSocketStream<DuplexStream>,
        tx: &mpsc::Sender<CapturedFrame>,
        frames: &[MicFrame],
        gap: Option<usize>,
    ) -> Value {
        // The original Python detector first crossed 0.5 on frame 92.
        for (i, frame) in frames[..92].iter().enumerate() {
            tx.send(CapturedFrame {
                pcm: frame.clone(),
                interrupted: gap == Some(i),
            })
            .await
            .unwrap();
        }
        let wake = event(peer).await;
        assert_eq!(wake["type"], "wake_detected");
        assert!((wake["confidence"].as_f64().unwrap() - 0.757).abs() < 0.03);
        wake
    }

    #[tokio::test]
    async fn recorded_wake_preserves_command_and_rearms_after_suppression_and_sleep() {
        let dir = PathBuf::from(
            std::env::var_os("POKO_ASSET_DIR").unwrap_or_else(|| "/opt/poko/assets".into()),
        );
        let mut detector = WakeDetector::load(&dir, &dir.join(crate::wake::DEFAULT_MODEL)).unwrap();
        let (_, frames) = recording(Path::new(
            "../tests/fixtures/satellite/hey-jarvis-command.wav",
        ))
        .unwrap();
        let frames = frames.collect::<Result<Vec<_>>>().unwrap();
        let (a, b) = duplex(256 * 1024);
        let mut ws = WebSocketStream::from_raw_socket(a, Role::Client, None).await;
        let mut peer = WebSocketStream::from_raw_socket(b, Role::Server, None).await;
        let (tx, mut rx) = mpsc::channel(512);
        let (ack_tx, mut acks) = watch::channel(Ack::default());
        let mut output = TestSpeaker::default();
        let mut session = Session {
            name: "room",
            detector: &mut detector,
            threshold: 0.5,
            assets: &dir,
        };
        let client = session.run(&mut ws, &mut output, &mut rx, &mut acks);
        let server = async {
            assert_eq!(
                event(&mut peer).await,
                json!({"type":"hello","satellite_id":"room","mode":"standby","local_timers":true})
            );
            reply(
                &mut peer,
                json!({"type":"timer_schedule", "token":"armed",
                                   "timers":[{"id":"kitchen", "remaining_ms":600000}]}),
            )
            .await;
            assert_eq!(
                event(&mut peer).await,
                json!({"type":"timer_ack","token":"armed","armed":true})
            );
            let losing_wake = recorded_wake(&mut peer, &tx, &frames, Some(60)).await;
            assert!(losing_wake.get("signature").is_none());
            for frame in &frames[92..] {
                tx.send(captured(frame)).await.unwrap();
            }
            // Wait until the losing command is buffered. Also put a recognizable
            // wake in the capture queue at the instant the suppression arrives.
            drop(tx.reserve_many(tx.max_capacity()).await.unwrap());
            for frame in &frames[..92] {
                tx.try_send(captured(frame)).unwrap();
            }
            reply(&mut peer, json!({"type":"wake_suppressed"})).await;
            fence(&mut peer).await;
            drop(tx.reserve_many(tx.max_capacity()).await.unwrap());
            fence(&mut peer).await;

            let mut sequence = 0;
            let mut history = SignatureHistory::new();
            for frame in &frames[60..92] {
                history.push(frame);
            }
            let expected_signature = json!(history.take().unwrap());
            for epoch in 0..2 {
                let wake = recorded_wake(&mut peer, &tx, &frames, None).await;
                assert_eq!(wake["signature"], expected_signature);
                for frame in &frames[92..] {
                    tx.send(captured(frame)).await.unwrap();
                }
                reply(
                    &mut peer,
                    json!({"type":"state","awake":true,"stream_epoch":epoch}),
                )
                .await;
                // Twelve pre-roll frames, then every remaining sample of the utterance.
                for frame in &frames[80..] {
                    let bytes = peer.next().await.unwrap().unwrap().into_data();
                    assert_eq!(&bytes[..], &frame.encode(epoch, sequence));
                    sequence += 1;
                }
                if epoch == 0 {
                    // A suppression outside the candidate handshake has no effect.
                    reply(&mut peer, json!({"type":"wake_suppressed"})).await;
                    fence(&mut peer).await;
                }
                // Output frames from a previous epoch must never reach the DAC.
                for output_epoch in [epoch + 5, epoch] {
                    let mut data = vec![2];
                    data.extend(output_epoch.to_be_bytes());
                    data.extend(0_u32.to_be_bytes());
                    data.extend(0_u64.to_be_bytes());
                    data.extend(42_i16.to_le_bytes());
                    peer.send(Message::Binary(data.into())).await.unwrap();
                }
                ack_tx.send_replace(Ack {
                    epoch,
                    played: 1,
                    active: false,
                });
                assert_eq!(
                    event(&mut peer).await,
                    json!({
                        "type":"playback_ack","stream_epoch":epoch,"played_sample_pos":1,"playback_active":false
                    })
                );
                reply(&mut peer, json!({"type":"flush","stream_epoch":epoch+1})).await;
                reply(
                    &mut peer,
                    json!({"type":"state","awake":false,"stream_epoch":epoch+1}),
                )
                .await;
                reply(
                    &mut peer,
                    json!({"type":"sleep_notice","pending_tasks":epoch==0}),
                )
                .await;
                // A ping/pong fences the preceding control events before the next wake.
                fence(&mut peer).await;
            }
            peer.close(None).await.unwrap();
        };
        let (result, _) = timeout(Duration::from_secs(15), async {
            tokio::join!(client, server)
        })
        .await
        .unwrap();
        result.unwrap();
        assert_eq!(output.deadlines, vec![600000]);
        assert_eq!(output.epochs, vec![1, 2]);
        assert_eq!(output.audio.len(), 2);
        for (epoch, frame) in output.audio.iter().enumerate() {
            assert_eq!(
                (frame.epoch, frame.end, &frame.samples[..]),
                (epoch as u32, 1, &[42][..])
            );
        }
        assert_eq!(
            output.prompts,
            vec![dir.join("sleep-busy.wav"), dir.join("sleep.wav")]
        );
    }
}
