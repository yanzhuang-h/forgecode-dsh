// A Cordis tool guard narrows the SDK profile for this session.
// The host runs pytest separately. The model has no shell tool here.
export const name = 'forgecode-scope'
export const inject = ['tools']

function relative(path) {
  return typeof path === 'string' && path.length > 0 &&
    !path.startsWith('/') && !path.startsWith('~') &&
    !path.includes('\\') && !path.includes(':') &&
    !path.split('/').some(part => part === '..' || part.startsWith('.') && part !== '.')
}

export function apply(ctx, { sources, tests, newTest, chat }) {
  const files = new Set([...sources, ...tests])
  if (chat) {
    // Only a successful write makes a new path readable and editable.
    ctx.on('tools/result', (exec, result) => {
      if (exec.name === 'write' && result.isError === false) files.add(exec.arguments.file_path)
    })
  }
  ctx.tools.guard(exec => {
    const args = exec.arguments ?? {}
    if (exec.parent || exec.host) return 'ForgeCode requires a direct tool call'
    if (['glob', 'grep'].includes(exec.name)) {
      if (relative(args.path ?? '.') && (exec.name !== 'glob' || relative(args.pattern))) return
    }
    const file = args.file_path
    if (relative(file)) {
      if (exec.name === 'read' && files.has(file)) return
      if (args.sandbox_permissions === 'workspace-write') {
        if (exec.name === 'edit' && (sources.includes(file) || (chat && files.has(file)))) return
        if (exec.name === 'write' && !chat && file === newTest) return
        // Python also checks the full path policy before presenting each approval.
        if (chat && exec.name === 'write' && !files.has(file) &&
            /\.(py|js|ts|jsx|tsx|md|rs|go|java|css|html)$/i.test(file)) {
          return
        }
      }
    }
    if (chat) return 'Use a relative project path and request workspace-write for edit/write.'
    return 'ForgeCode only allows project search, listed Python files and one new regression test.'
  })
}
