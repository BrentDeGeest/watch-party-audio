// Runs in the phone's sound thread: collects the microphone in pieces of about 20 ms.
registerProcessor("wpa-mic", class extends AudioWorkletProcessor {
  constructor() { super(); this.buf = new Int16Array(Math.round(sampleRate / 50)); this.n = 0; }
  process(inputs) {
    const x = inputs[0][0];
    if (x) for (let i = 0; i < x.length; i++) {
      this.buf[this.n++] = Math.max(-1, Math.min(1, x[i])) * 32767;
      if (this.n === this.buf.length) { this.port.postMessage(this.buf.slice()); this.n = 0; }
    }
    return true;
  }
});
