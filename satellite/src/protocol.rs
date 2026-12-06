use anyhow::{Result, ensure};
use serde::{Deserialize, Serialize};

pub const SIGNATURE_FRAMES: usize = 32;
pub type WakeSignature = [[u8; 4]; SIGNATURE_FRAMES];

#[derive(Clone, Debug, PartialEq)]
pub struct MicFrame(pub [i16; 320]);

impl MicFrame {
    pub fn encode(&self, epoch: u32, seq: u32) -> Vec<u8> {
        let mut wire = Vec::with_capacity(17 + 640);
        wire.push(1);
        wire.extend(epoch.to_be_bytes());
        wire.extend(seq.to_be_bytes());
        wire.extend((u64::from(seq) * 320).to_be_bytes());
        for sample in self.0 {
            wire.extend(sample.to_le_bytes());
        }
        wire
    }
}

pub struct SpeakerFrame {
    pub samples: Vec<i16>,
    pub end: u64,
    pub epoch: u32,
}

impl SpeakerFrame {
    pub fn decode(wire: &[u8]) -> Result<Self> {
        ensure!(
            (19..=977).contains(&wire.len()) && wire.len() % 2 == 1 && wire[0] == 2,
            "invalid server PCM frame"
        );
        let epoch = u32::from_be_bytes(wire[1..5].try_into()?);
        let pos = u64::from_be_bytes(wire[9..17].try_into()?);
        let samples: Vec<_> = wire[17..]
            .as_chunks::<2>()
            .0
            .iter()
            .copied()
            .map(i16::from_le_bytes)
            .collect();
        let end = pos
            .checked_add(samples.len() as u64)
            .ok_or_else(|| anyhow::anyhow!("invalid sample position"))?;
        Ok(Self {
            samples,
            end,
            epoch,
        })
    }
}

#[derive(Serialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum ClientEvent<'a> {
    Hello {
        satellite_id: &'a str,
        mode: &'static str,
        local_timers: bool,
    },
    TimerAck {
        token: String,
        armed: bool,
    },
    WakeDetected {
        confidence: f32,
        #[serde(skip_serializing_if = "Option::is_none")]
        signature: Option<WakeSignature>,
    },
    BargeIn {
        played_sample_pos: u64,
    },
    PlaybackAck {
        stream_epoch: u32,
        played_sample_pos: u64,
        playback_active: bool,
    },
}

#[derive(Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum ServerEvent {
    TimerSchedule {
        token: String,
        timers: Vec<crate::timers::ScheduledTimer>,
    },
    WakeSuppressed,
    State {
        awake: bool,
        stream_epoch: u32,
    },
    Flush {
        stream_epoch: u32,
    },
    SleepNotice {
        pending_tasks: bool,
    },
    #[serde(other)]
    Other,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn incomplete_signature_is_omitted_from_wake() {
        let wake = ClientEvent::WakeDetected {
            confidence: 0.75,
            signature: None,
        };
        assert_eq!(
            serde_json::to_value(wake).unwrap(),
            serde_json::json!({"type": "wake_detected", "confidence": 0.75})
        );
    }

    #[test]
    fn wire_matches_python_struct_and_pcm_endianness() {
        let wire = MicFrame([0x1234; 320]).encode(1, 2);
        assert_eq!(
            &wire[..19],
            &[
                1, 0, 0, 0, 1, 0, 0, 0, 2, 0, 0, 0, 0, 0, 0, 2, 128, 0x34, 0x12
            ]
        );
        let mut reply = wire[..19].to_vec();
        reply[0] = 2;
        let frame = SpeakerFrame::decode(&reply).unwrap();
        assert_eq!(
            (frame.epoch, frame.end, frame.samples),
            (1, 641, vec![0x1234])
        );
    }
}
