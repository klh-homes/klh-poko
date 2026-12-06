// Schedule on a separate audio clock so stopping the mic or closing Live leaves alarms armed.
let context;
let schedule = [];
const oscillators = new Set();

export function timerDevice() {
  if (!window.crypto?.randomUUID) return null;
  try {
    let id = sessionStorage.getItem("poko.timer-device");
    if (!id) {
      id = "web-" + crypto.randomUUID();
      sessionStorage.setItem("poko.timer-device", id);
    }
    return id;
  } catch {
    return null;
  }
}

export async function enableTimerAudio() {
  context ??= new AudioContext();
  await context.resume();
  arm();
}

export function applyTimerSchedule(timers) {
  const now = performance.now();
  schedule = timers.map(t => now + t.remaining_ms);
  return arm();
}

function arm() {
  for (const oscillator of oscillators) {
    try {
      oscillator.stop();
    } catch {
      // Oscillator may already have ended before onended fired.
    }
  }
  oscillators.clear();
  if (!schedule.length) return true;
  if (context?.state !== "running") return false;
  const now = performance.now();
  for (const due of schedule) {
    if (due < now - 50) continue;
    const start = context.currentTime + Math.max(0, due - now) / 1000;
    const oscillator = context.createOscillator();
    const volume = context.createGain();
    oscillator.frequency.value = 880;
    volume.gain.value = 0;
    for (let i = 0; i < 3; i++) {
      const beat = start + i / 3;
      volume.gain.setValueAtTime(0, beat);
      volume.gain.linearRampToValueAtTime(0.15, beat + 0.005);
      volume.gain.setValueAtTime(0.15, beat + 0.15);
      volume.gain.linearRampToValueAtTime(0, beat + 0.16);
    }
    oscillator.connect(volume).connect(context.destination);
    oscillator.start(start);
    oscillator.stop(start + 1);
    oscillators.add(oscillator);
    oscillator.onended = () => {
      oscillator.disconnect();
      volume.disconnect();
      oscillators.delete(oscillator);
    };
  }
  return true;
}
