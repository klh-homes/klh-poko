use std::{collections::VecDeque, f32::consts::TAU};

use crate::protocol::{MicFrame, SIGNATURE_FRAMES, WakeSignature};

// A 320-sample frame at 16 kHz has 50 Hz DFT bins. Endpoints are exclusive
// on the right: 150–400, 400–1000, 1000–2200 and 2200–4000 Hz.
const SAMPLES: usize = 320;
const BAND_EDGES: [usize; 5] = [3, 8, 20, 44, 80];

pub struct SignatureHistory {
    frames: VecDeque<[u8; 4]>,
    window: [f32; SAMPLES],
    coefficients: [f32; BAND_EDGES[4] - BAND_EDGES[0]],
}

impl SignatureHistory {
    pub fn new() -> Self {
        Self {
            frames: VecDeque::with_capacity(SIGNATURE_FRAMES),
            // Periodic Hann window, with PCM16 scaled to full scale.
            window: std::array::from_fn(|i| {
                (0.5 - 0.5 * (TAU * i as f32 / SAMPLES as f32).cos()) / 32768.
            }),
            coefficients: std::array::from_fn(|i| {
                2. * (TAU * (i + BAND_EDGES[0]) as f32 / SAMPLES as f32).cos()
            }),
        }
    }

    pub fn push(&mut self, frame: &MicFrame) {
        let samples: [f32; SAMPLES] =
            std::array::from_fn(|i| f32::from(frame.0[i]) * self.window[i]);
        let bands = std::array::from_fn(|band| {
            let start = BAND_EDGES[band] - BAND_EDGES[0];
            let end = BAND_EDGES[band + 1] - BAND_EDGES[0];
            let mut energy = 0.;
            for &coeff in &self.coefficients[start..end] {
                // Goertzel power for one positive-frequency bin.
                let (mut prev, mut prev2) = (0., 0.);
                for &sample in &samples {
                    (prev, prev2) = (sample + coeff * prev - prev2, prev);
                }
                energy += prev * prev + prev2 * prev2 - coeff * prev * prev2;
            }
            // One-sided mean-square power, corrected for Hann window energy.
            // Encode -80..0 dBFS in 1 dB steps; zero power maps to the floor.
            let power = 2. * energy / ((SAMPLES * SAMPLES) as f32 * (3. / 8.));
            (80. + 10. * power.max(1e-8).log10()).round().clamp(0., 80.) as u8
        });
        if self.frames.len() == SIGNATURE_FRAMES {
            self.frames.pop_front();
        }
        self.frames.push_back(bands);
    }

    pub fn take(&mut self) -> Option<WakeSignature> {
        let signature = self.frames.make_contiguous().first_chunk().copied();
        self.clear();
        signature
    }

    pub fn clear(&mut self) {
        self.frames.clear();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn tone(hz: f32, amplitude: f32) -> MicFrame {
        MicFrame(std::array::from_fn(|i| {
            (amplitude * (TAU * hz * i as f32 / 16000.).sin()).round() as i16
        }))
    }

    #[test]
    fn bands_share_a_decibel_scale_and_reject_quiet_background() {
        let mut history = SignatureHistory::new();
        let mut rng = 42_u32;
        for (band, hz) in [250., 700., 1600., 3000.].into_iter().enumerate() {
            let quiet = tone(hz, 2048.);
            history.push(&quiet);
            history.push(&tone(hz, 4096.));
            let mut noisy = quiet;
            for sample in &mut noisy.0 {
                rng = rng.wrapping_mul(1664525).wrapping_add(1013904223);
                *sample += (rng >> 26) as i16 - 32;
            }
            history.push(&noisy);
            let [quiet, loud, noisy] = history.frames.make_contiguous() else {
                panic!("expected three frames");
            };
            // Peak 1/16 full scale is -27 dBFS RMS for a sine.
            assert_eq!((quiet[band], loud[band], noisy[band]), (53, 59, 53));
            for other in (0..4).filter(|other| *other != band) {
                assert_eq!(quiet[other], 0);
                assert!(noisy[other] + 25 < noisy[band]);
            }
            history.clear();
        }
    }

    #[test]
    fn history_requires_32_new_frames_and_keeps_the_latest_in_order() {
        let mut history = SignatureHistory::new();
        let silence = MicFrame([0; SAMPLES]);
        let pulse = tone(250., 2048.);
        for _ in 0..31 {
            history.push(&pulse);
        }
        assert!(history.take().is_none());
        history.push(&pulse);
        history.clear();
        for _ in 0..32 {
            history.push(&silence);
        }
        history.push(&pulse);
        let signature = history.take().unwrap();
        assert_eq!(signature[..31], [[0; 4]; 31]);
        assert_eq!(signature[31], [53, 0, 0, 0]);
        history.push(&silence);
        assert!(history.take().is_none());
    }
}
