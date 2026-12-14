import { realpathSync } from 'node:fs';
import { isAbsolute, relative, resolve, sep } from 'node:path';
import { apply as applyFileTools, Config as fileConfig } from '@deepseek-ai/dsh-tool-fs';
import { apply as applySearchTools, Config as searchConfig } from '@deepseek-ai/dsh-tool-fs-search';

export const name = 'staged-file-tools';
export const inject = ['tools', 'fs', 'systemPrompt', 'subprocess', 'workingDirectory'];

const denied = 'File tool access is limited to staged inputs.';
const searchTools = new Set(['glob', 'grep']);

function isWithin(root, path) {
  const suffix = relative(root, path);
  return suffix !== '..' && !suffix.startsWith(`..${sep}`) && !isAbsolute(suffix);
}

export async function apply(ctx, { root }) {
  const staged = realpathSync.native(root);
  if (staged !== realpathSync.native(process.cwd())) {
    throw new Error('Staged inputs must be the dsh working directory.');
  }

  // Register the guard before mounting the only model-facing file tools.
  ctx.tools.guard(exec => {
    const search = searchTools.has(exec.name);
    if (exec.name !== 'read' && !search) return denied;
    const requested = search ? exec.arguments?.path ?? '.' : exec.arguments?.file_path;
    if (typeof requested !== 'string' || !requested.trim() || requested.startsWith('~')) return denied;
    // Accept ordinary relative and drive-absolute paths with identical meaning to dsh and ripgrep.
    const tail = requested.replace(/^[a-z]:[\\/]/i, '');
    if (/^[\\/]/.test(tail) || /[:\0]/.test(tail) || tail.split(/[\\/]/).includes('..')) return denied;
    const cwd = exec.agent ? ctx.workingDirectory.get(exec.agent.session) : process.cwd();
    const target = resolve(cwd, requested);
    if (!isWithin(staged, target)) return denied;
    try {
      if (realpathSync.native(cwd) !== staged || !isWithin(staged, realpathSync.native(target))) return denied;
    } catch {
      return denied;
    }
  });

  applyFileTools(ctx, fileConfig({ readImage: false, write: false, edit: false, applyPatch: false }));
  // Ripgrep also consults ignore files by default. Confine those lookups to the search tree.
  const searchContext = ctx.extend({ subprocess: {
    spawn({ argv: [executable, ...args], ...spec }) {
      return ctx.subprocess.spawn({ ...spec, argv: [executable, '--no-ignore-parent', '--no-ignore-global', ...args] });
    },
  } });
  await applySearchTools(searchContext, searchConfig({ sampleOverCapGlobResults: true }));
}
