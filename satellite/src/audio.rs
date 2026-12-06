use std::{
    collections::VecDeque,
    env,
    path::Path,
    sync::{Arc, Mutex},
    time::{Duration, Instant},
};

use anyhow::{Context, Result, bail, ensure};
use portaudio as pa;
use tokio::sync::{mpsc, watch};

use crate::protocol::{MicFrame, SpeakerFrame};

#[derive(Debug)]
pub struct CapturedFrame {
    pub pcm: MicFrame,
    // The driver reported missing samples, or delivery skipped a frame.
    pub interrupted: bool,
}

#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct Ack {
    pub epoch: u32,
    pub played: u64,
    pub active: bool,
}

struct Chunk {
    samples: Vec<i16>,
    offset: usize,
    end: Option<u64>,
}

#[derive(Default)]
struct Playback {
    alarms: crate::timers::Alarms,
    queue: VecDeque<Chunk>,
    // A frame is acknowledged only after the output device's DAC deadline.
    dac: VecDeque<(f64, u64)>,
    ack: Ack,
    mute_until: Option<Instant>,
}

impl Playback {
    fn flush(&mut self, epoch: u32) {
        self.queue.clear();
        self.dac.clear();
        self.ack.epoch = epoch;
        self.ack.active = false;
    }

    fn render(&mut self, out: &mut [i16], current: f64, dac_start: f64) -> Option<Ack> {
        let before = self.ack;
        while self.dac.front().is_some_and(|&(when, _)| when <= current) {
            self.ack.played = self.dac.pop_front().unwrap().1;
        }
        out.fill(0);
        let mut written = 0;
        while written < out.len() {
            let Some(chunk) = self.queue.front_mut() else {
                break;
            };
            let take = (out.len() - written).min(chunk.samples.len() - chunk.offset);
            out[written..written + take]
                .copy_from_slice(&chunk.samples[chunk.offset..chunk.offset + take]);
            written += take;
            chunk.offset += take;
            let delivery = dac_start + written as f64 / 24000.;
            if chunk.end.is_none() {
                self.mute_until = Some(
                    Instant::now() + Duration::from_secs_f64((delivery - current).max(0.) + 0.25),
                );
            }
            if chunk.offset == chunk.samples.len() {
                if let Some(pos) = chunk.end {
                    self.dac.push_back((delivery, pos));
                }
                self.queue.pop_front();
            }
        }
        self.alarms.render(out, Instant::now());
        self.ack.active = !self.dac.is_empty();
        (self.ack.active != before.active || self.ack.played / 4800 != before.played / 4800)
            .then_some(self.ack)
    }
}

pub trait Output {
    fn enqueue(&mut self, frame: SpeakerFrame) -> Result<()>;
    fn flush(&mut self, epoch: u32) -> Result<()>;
    fn status(&self) -> (bool, u64);
    fn farewell(&mut self, path: &Path) -> Result<()>;
    fn schedule(&mut self, timers: &[crate::timers::ScheduledTimer]) -> bool;
    fn ringing(&self) -> bool;
}

pub struct Speakerphone {
    _input: pa::Stream<pa::NonBlocking, pa::Input<i16>>,
    output: pa::Stream<pa::NonBlocking, pa::Output<i16>>,
    playback: Arc<Mutex<Playback>>,
}

fn params(pa: &pa::PortAudio, input: bool, var: &str) -> Result<pa::StreamParameters<i16>> {
    let name = env::var(var).unwrap_or_default();
    let index = if name.is_empty() {
        if input {
            pa.default_input_device()?
        } else {
            pa.default_output_device()?
        }
    } else {
        let mut matches = Vec::new();
        for dev in pa.devices()? {
            let (id, info) = dev?;
            let channels = if input {
                info.max_input_channels
            } else {
                info.max_output_channels
            };
            if channels > 0 && (info.name == name || id.0.to_string() == name) {
                matches.push(id);
            }
        }
        let [id] = matches.as_slice() else {
            bail!("expected one audio device matching {var}={name}")
        };
        *id
    };
    let info = pa.device_info(index)?;
    Ok(pa::StreamParameters::new(
        index,
        1,
        true,
        if input {
            info.default_low_input_latency
        } else {
            info.default_low_output_latency
        },
    ))
}

impl Speakerphone {
    pub fn open(mic: mpsc::Sender<CapturedFrame>, acks: watch::Sender<Ack>) -> Result<Self> {
        let pa = pa::PortAudio::new()?;
        let state = Arc::new(Mutex::new(Playback::default()));
        let renderer = state.clone();
        let mut output = pa.open_non_blocking_stream(
            pa::OutputStreamSettings::new(params(&pa, false, "POKO_OUTPUT_DEVICE")?, 24000., 480),
            move |pa::OutputStreamCallbackArgs { buffer, time, .. }| {
                if let Some(ack) =
                    renderer
                        .lock()
                        .unwrap()
                        .render(buffer, time.current, time.buffer_dac)
                {
                    acks.send_replace(ack);
                }
                pa::Continue
            },
        )?;
        let mut skipped = false;
        let mut input = pa.open_non_blocking_stream(
            pa::InputStreamSettings::new(params(&pa, true, "POKO_INPUT_DEVICE")?, 16000., 320),
            move |pa::InputStreamCallbackArgs { buffer, flags, .. }| {
                use pa::stream_callback_flags::CallbackFlags;
                skipped = match <[i16; 320]>::try_from(buffer) {
                    Ok(samples) => mic
                        .try_send(CapturedFrame {
                            pcm: MicFrame(samples),
                            interrupted: skipped
                                || flags.intersects(
                                    CallbackFlags::INPUT_OVERFLOW | CallbackFlags::INPUT_UNDERFLOW,
                                ),
                        })
                        .is_err(),
                    Err(_) => true,
                };
                pa::Continue
            },
        )?;
        output.start()?;
        input.start()?;
        Ok(Self {
            _input: input,
            output,
            playback: state,
        })
    }
}

impl Speakerphone {
    pub fn reset_connection(&mut self) -> Result<()> {
        self.output.abort()?;
        let mut p = self.playback.lock().unwrap();
        p.flush(0);
        p.ack = Ack::default();
        drop(p);
        self.output.start()?;
        Ok(())
    }
}

impl Output for Speakerphone {
    fn ringing(&self) -> bool {
        self.playback.lock().unwrap().alarms.ringing()
    }
    fn schedule(&mut self, timers: &[crate::timers::ScheduledTimer]) -> bool {
        self.playback
            .lock()
            .unwrap()
            .alarms
            .sync(timers, Instant::now())
    }
    fn enqueue(&mut self, frame: SpeakerFrame) -> Result<()> {
        let mut p = self.playback.lock().unwrap();
        ensure!(p.queue.len() < 1500, "playback exceeded 30 seconds");
        p.queue.push_back(Chunk {
            samples: frame.samples,
            offset: 0,
            end: Some(frame.end),
        });
        Ok(())
    }
    fn status(&self) -> (bool, u64) {
        let p = self.playback.lock().unwrap();
        (
            p.ack.active || !p.queue.is_empty() || p.mute_until.is_some_and(|t| t > Instant::now()),
            p.ack.played,
        )
    }
    fn flush(&mut self, epoch: u32) -> Result<()> {
        self.output.abort()?;
        self.playback.lock().unwrap().flush(epoch);
        self.output.start()?;
        Ok(())
    }
    fn farewell(&mut self, path: &Path) -> Result<()> {
        let mut reader =
            hound::WavReader::open(path).with_context(|| format!("open {}", path.display()))?;
        let spec = reader.spec();
        ensure!(
            (spec.channels, spec.sample_rate, spec.bits_per_sample) == (1, 24000, 16),
            "invalid farewell format"
        );
        let samples = reader.samples::<i16>().collect::<Result<Vec<_>, _>>()?;
        self.playback.lock().unwrap().queue.push_back(Chunk {
            samples,
            offset: 0,
            end: None,
        });
        Ok(())
    }
}

pub fn devices() -> Result<()> {
    for dev in pa::PortAudio::new()?.devices()? {
        let (id, info) = dev?;
        println!(
            "{}  {}  ({} in, {} out)",
            id.0, info.name, info.max_input_channels, info.max_output_channels
        );
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn ack_tracks_dac_and_flush_drops_unplayed_frames() {
        let mut p = Playback::default();
        p.queue.push_back(Chunk {
            samples: vec![42; 480],
            offset: 0,
            end: Some(480),
        });
        let mut out = [0; 480];
        assert!(p.render(&mut out, 0., 0.04).unwrap().active);
        assert_eq!(out, [42; 480]);
        assert!(p.render(&mut out, 0.02, 0.06).is_none());
        assert_eq!(
            p.render(&mut out, 0.061, 0.1).unwrap(),
            Ack {
                epoch: 0,
                played: 480,
                active: false
            }
        );
        p.queue.push_back(Chunk {
            samples: vec![5; 480],
            offset: 0,
            end: Some(960),
        });
        p.flush(1);
        assert!(p.render(&mut out, 1., 1.04).is_none());
        assert_eq!(out, [0; 480]);
        assert_eq!(p.ack.played, 480);
    }
}
