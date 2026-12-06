//! Local alarm clock, rendered by the sound device even when the socket is closed.
use serde::Deserialize;
use std::time::{Duration, Instant};

#[derive(Deserialize)]
pub struct ScheduledTimer {
    pub remaining_ms: u64,
}

#[derive(Default)]
pub struct Alarms {
    deadlines: Vec<Instant>,
    sample: Option<usize>,
}

const RATE: usize = 24_000;
const BEAT: usize = RATE / 3;

impl Alarms {
    pub fn ringing(&self) -> bool {
        self.sample.is_some()
    }

    pub fn sync(&mut self, timers: &[ScheduledTimer], now: Instant) -> bool {
        if timers.len() > 16 || timers.iter().any(|t| t.remaining_ms > 86_400_000) {
            return false;
        }
        self.deadlines = timers
            .iter()
            .map(|t| now + Duration::from_millis(t.remaining_ms))
            .collect();
        true
    }

    pub fn render(&mut self, out: &mut [i16], now: Instant) {
        let before = self.deadlines.len();
        self.deadlines.retain(|time| *time > now);
        if before != self.deadlines.len() {
            self.sample = Some(0);
        }
        let Some(mut pos) = self.sample else { return };
        for s in out {
            if pos >= BEAT * 3 {
                self.sample = None;
                return;
            }
            let within = pos % BEAT;
            if within < BEAT / 2 {
                let envelope = within.min(BEAT / 2 - within).min(120) as f32 / 120.0;
                let phase = pos as f32 * 880.0 * std::f32::consts::TAU / RATE as f32;
                *s = s.saturating_add((6000.0 * envelope * phase.sin()) as i16);
            }
            pos += 1;
        }
        self.sample = Some(pos);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn countdown_rings_once_without_a_connection_and_schedule_can_change() {
        let clock = Instant::now();
        let at = |ms| clock + Duration::from_millis(ms);
        let mut alarms = Alarms::default();
        let render = |alarms: &mut Alarms, now| {
            let mut buffer = vec![0; RATE + 1];
            alarms.render(&mut buffer, now);
            buffer.into_iter().any(|s| s != 0)
        };
        assert!(alarms.sync(
            &[ScheduledTimer {
                remaining_ms: 300_000
            }],
            clock
        ));
        assert!(!render(&mut alarms, at(30_000)));
        assert!(alarms.sync(
            &[ScheduledTimer {
                remaining_ms: 390_000
            }],
            at(30_000)
        ));
        assert!(!render(&mut alarms, at(300_000)));
        assert!(render(&mut alarms, at(420_000)));
        assert!(!render(&mut alarms, at(421_000)));
        alarms.sync(&[ScheduledTimer { remaining_ms: 30 }], at(422_000));
        alarms.sync(&[], at(422_001));
        assert!(!render(&mut alarms, at(423_000)));
    }
}
