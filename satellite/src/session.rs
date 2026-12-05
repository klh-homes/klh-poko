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
    audio::{Ack, Output},
    protocol::{ClientEvent, MicFrame, ServerEvent, SpeakerFrame},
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
        mut mic: mpsc::Receiver<MicFrame>,
        mut acks: watch::Receiver<Ack>,
    ) -> Result<()> {
        let mut mode = Mode::Standby;
        let mut buffer = VecDeque::new();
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
            },
        )
        .await?;
        loop {
            tokio::select! {
                frame = mic.recv() => {
                    let Some(frame) = frame else { break };
                    match mode {
                        Mode::Standby => {
                            if speaker.status().0 {
                                continue;
                            }
                            let score = self.detector.score(&frame)?;
                            if buffer.len() == 12 {
                                buffer.pop_front();
                            }
                            buffer.push_back(frame);
                            if let Some(confidence) = score.filter(|s| *s >= self.threshold) {
                                mode = Mode::Connecting;
                                send(socket, ClientEvent::WakeDetected { confidence }).await?;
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
    use crate::{protocol::SpeakerFrame, recording};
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
        audio: Vec<SpeakerFrame>,
        epochs: Vec<u32>,
    }
    impl Output for TestSpeaker {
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

    #[tokio::test]
    async fn recorded_wake_preserves_command_and_rearms_after_sleep() {
        let dir = PathBuf::from(
            std::env::var_os("POKO_ASSET_DIR").unwrap_or_else(|| "/opt/poko/assets".into()),
        );
        let mut detector = WakeDetector::load(&dir).unwrap();
        let frames = recording(Path::new(
            "../tests/fixtures/satellite/hey-jarvis-command.wav",
        ))
        .unwrap()
        .collect::<Result<Vec<_>>>()
        .unwrap();
        let (a, b) = duplex(256 * 1024);
        let mut ws = WebSocketStream::from_raw_socket(a, Role::Client, None).await;
        let mut peer = WebSocketStream::from_raw_socket(b, Role::Server, None).await;
        let (tx, rx) = mpsc::channel(512);
        let (ack_tx, acks) = watch::channel(Ack::default());
        let mut output = TestSpeaker::default();
        let mut session = Session {
            name: "room",
            detector: &mut detector,
            threshold: 0.5,
            assets: &dir,
        };
        let client = session.run(&mut ws, &mut output, rx, acks);
        let server = async {
            assert_eq!(
                event(&mut peer).await,
                json!({"type":"hello","satellite_id":"room","mode":"standby"})
            );
            let mut sequence = 0;
            for epoch in 0..2 {
                // The original Python detector first crossed 0.5 on frame 92 of this recording.
                for frame in &frames[..92] {
                    tx.send(frame.clone()).await.unwrap();
                }
                let wake = event(&mut peer).await;
                assert_eq!(wake["type"], "wake_detected");
                assert!((wake["confidence"].as_f64().unwrap() - 0.757).abs() < 0.03);
                for frame in &frames[92..] {
                    tx.send(frame.clone()).await.unwrap();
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
                peer.send(Message::Ping(vec![1].into())).await.unwrap();
                assert!(matches!(
                    peer.next().await.unwrap().unwrap(),
                    Message::Pong(_)
                ));
            }
            peer.close(None).await.unwrap();
        };
        let (result, _) = timeout(Duration::from_secs(15), async {
            tokio::join!(client, server)
        })
        .await
        .unwrap();
        result.unwrap();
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
