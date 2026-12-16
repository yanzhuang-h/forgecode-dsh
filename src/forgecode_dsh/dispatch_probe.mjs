// Read-only timing of the first turn of a fresh, single-agent evaluation.
// The host supplies a private destination outside the model workspace.
import { writeFileSync } from 'node:fs'

export const name = 'forgecode-dispatch-probe'

const clock = () => Math.round(performance.now())

// Watch only the first call inside the first pre-step of a disposable evaluation.
// Preserve the receiver, arguments, synchronous throws and original return value
// (including the promise object). No arguments or return values enter the trace.
function observeOnce(target, key, record, field) {
  const own = Object.getOwnPropertyDescriptor(target, key)
  const original = target[key]
  if (typeof original !== 'function' || (own && (!own.configurable || !own.writable))) return
  function restore() {
    try {
      // Leave any later owner of this property alone.
      if (Object.getOwnPropertyDescriptor(target, key)?.value !== measured) return
      if (own) Object.defineProperty(target, key, own)
      else Reflect.deleteProperty(target, key)
    } catch {}
  }
  function measured(...args) {
    restore()
    const start = clock()
    const finish = () => { record[field] = clock() - start }
    const pending = Reflect.apply(original, this, args)
    if (key === 'dlopen' || key === 'getReport') finish()
    else {
      // Observe settlement without replacing an error or delaying the caller.
      try { Promise.prototype.then.call(pending, finish, finish) } catch {}
    }
    return pending
  }
  Object.defineProperty(target, key, {
    configurable: true, writable: true, enumerable: own?.enumerable ?? false, value: measured,
  })
  return restore
}

function observePreStep(ctx, record) {
  const restores = []
  let baseline
  try { baseline = performance.eventLoopUtilization() } catch {}
  for (const [service, method, field] of [
    ['sessions', 'flush', 'session_flush_ms'],
    ['skills', 'snapshot', 'skill_snapshot_ms'],
    [null, 'dlopen', 'native_load_ms'],
    ['report', 'getReport', 'node_report_ms'],
  ]) {
    try {
      const target = service === 'report' ? process.report : service === null ? process : ctx.get(service)
      const restore = observeOnce(target, method, record, field)
      if (restore) restores.push(restore)
    } catch {} // Optional or immutable services need no fallback.
  }
  return () => {
    for (const restore of restores) restore()
    // These samples can overlap with the calls above. Active time includes
    // synchronous I/O and other work on this event loop, not just CPU time.
    if (baseline) {
      try {
        const { active, idle } = performance.eventLoopUtilization(baseline)
        record.loop_active_ms = Math.floor(active)
        record.loop_idle_ms = Math.floor(idle)
      } catch {}
    }
  }
}

export function apply(ctx, { output }) {
  const details = {}
  let session, started, prompt, assembled, before, settled, done = false

  ctx.on('session/event', (owner, event) => {
    if (done) return
    if (event.type === 'turn/start' && started === undefined) {
      started = clock()
      session = owner
    }
    if (event.type !== 'step/start' || owner !== session || started === undefined) return
    done = true
    const end = clock()
    const boundaries = [started, prompt, assembled, before, settled, end]
    const result = { engine_ms: end - started }
    if (boundaries.every((at, i) => Number.isInteger(at) && (!i || at >= boundaries[i - 1]))) {
      Object.assign(result, {
        before_assemble_ms: prompt - started,
        assemble_hook_ms: assembled - prompt,
        between_hooks_ms: before - assembled,
        pre_step_hook_ms: settled - before,
        after_pre_step_ms: end - settled,
        details,
      })
    }
    // Losing optional telemetry must never change model or tool execution.
    try { writeFileSync(output, JSON.stringify(result), { flag: 'wx', mode: 0o600 }) } catch {}
  })

  ctx.on('system-prompt/assemble', async (_presentation, _context, next) => {
    if (done || started === undefined || prompt !== undefined) return next()
    prompt = clock()
    try { return await next() } finally { assembled = clock() }
  }, { prepend: true })

  ctx.on('agent/pre-step', async (_proposal, next) => {
    if (done || started === undefined || before !== undefined) return next()
    before = clock()
    const stop = observePreStep(ctx, details)
    try { return await next() } finally {
      stop()
      settled = clock()
    }
  }, { prepend: true })
}
