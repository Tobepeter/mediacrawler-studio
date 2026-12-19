import {
  access,
  lstat,
  mkdir,
  readFile,
  readlink,
  stat,
  symlink,
  unlink,
} from 'node:fs/promises'
import { constants } from 'node:fs'
import { execFile } from 'node:child_process'
import os from 'node:os'
import path from 'node:path'
import { promisify } from 'node:util'

const run = promisify(execFile)

// macOS 命令入口：~/.local/bin 下指向当前应用的软链接，不需要管理员权限；
// 同一个按钮顺带装好引导技能（mediacrawler skill install），完整用法由命令自己输出，跟着应用版本走
export class CliInstall {
  constructor({
    packaged,
    resources,
    platform = process.platform,
    directory = path.join(os.homedir(), '.local', 'bin'),
    skillHome = path.join(os.homedir(), '.agents', 'skills', 'mediacrawler'),
  }) {
    this.packaged = packaged
    this.platform = platform
    this.target = path.join(resources, 'mediacrawler', 'mediacrawler')
    this.link = path.join(directory, 'mediacrawler')
    this.skillFile = path.join(skillHome, 'SKILL.md')
    this.busy = false
  }

  async skillInstalled() {
    try {
      return (await readFile(this.skillFile, 'utf8')).includes(
        '<!-- mediacrawler-skill -->',
      )
    } catch {
      return false
    }
  }

  async skill(action) {
    // 技能装不上不影响命令本身，状态里会显示
    try {
      await run(this.target, ['skill', action], { timeout: 60000 })
    } catch {
      // 忽略
    }
  }

  async status() {
    const supported = this.platform === 'darwin'
    const development = !this.packaged
    let available = false
    if (supported && this.packaged) {
      try {
        available =
          (await stat(this.target)).isFile() &&
          (
            await stat(path.join(path.dirname(this.target), '_internal'))
          ).isDirectory()
        await access(this.target, constants.X_OK)
      } catch (error) {
        if (!['ENOENT', 'ENOTDIR', 'EACCES'].includes(error.code)) throw error
        available = false
      }
    }
    let installed = false
    let conflict = false
    if (supported && !development) {
      try {
        const info = await lstat(this.link)
        installed =
          info.isSymbolicLink() &&
          path.resolve(path.dirname(this.link), await readlink(this.link)) ===
            this.target
        conflict = !installed
      } catch (error) {
        if (error.code !== 'ENOENT') throw error
      }
    }
    return {
      supported,
      development,
      available,
      installed,
      conflict,
      skill: installed && (await this.skillInstalled()),
      path: this.link,
    }
  }

  async change(action) {
    if (!['install', 'remove'].includes(action))
      return { ok: false, code: 'invalid' }
    if (this.busy) return { ok: false, code: 'busy' }
    this.busy = true
    try {
      const state = await this.status()
      if (!state.available) return { ok: false, code: 'unavailable' }
      if (state.conflict) return { ok: false, code: 'conflict' }
      if (action === 'install' && !state.installed) {
        await mkdir(path.dirname(this.link), { recursive: true })
        // 不使用覆盖/强制选项，保留其他来源的同名命令
        await symlink(this.target, this.link)
      }
      if (action === 'install') await this.skill('install')
      if (action === 'remove' && state.installed) {
        await this.skill('remove')
        await unlink(this.link)
      }
      return { ok: true, state: await this.status() }
    } catch (error) {
      const code = ['EACCES', 'EPERM', 'EROFS'].includes(error.code)
        ? 'permission'
        : error.code === 'EEXIST'
          ? 'conflict'
          : 'failed'
      return { ok: false, code }
    } finally {
      this.busy = false
    }
  }
}
