import { mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import * as esbuild from 'esbuild'

const ROOT = fileURLToPath(new URL('..', import.meta.url))
const UI_DIR = join(ROOT, 'ui')
const DIST_FILE = join(ROOT, 'dist', 'monitor-app.html')

const jsResult = await esbuild.build({
  entryPoints: [join(UI_DIR, 'main.js')],
  bundle: true,
  minify: true,
  platform: 'browser',
  format: 'iife',
  target: ['es2020'],
  write: false,
})

const cssResult = await esbuild.build({
  entryPoints: [join(UI_DIR, 'style.css')],
  bundle: false,
  minify: true,
  write: false,
})

const jsCode = jsResult.outputFiles[0].text.replace(/<\/script/gi, '<\\/script')
const cssCode = cssResult.outputFiles[0].text

const htmlTemplate = readFileSync(join(UI_DIR, 'index.html'), 'utf8')
const finalHtml = htmlTemplate
  .replace('/*__STYLE__*/', () => cssCode)
  .replace('/*__SCRIPT__*/', () => jsCode)

if (/<script[^>]+src\s*=\s*["']https?:/i.test(finalHtml)) {
  throw new Error('Offline bundle violation: external HTTP script detected')
}
if (/<link[^>]+href\s*=\s*["']https?:/i.test(finalHtml)) {
  throw new Error('Offline bundle violation: external HTTP stylesheet detected')
}

mkdirSync(dirname(DIST_FILE), { recursive: true })
writeFileSync(DIST_FILE, finalHtml, 'utf8')

const bytes = Buffer.byteLength(finalHtml, 'utf8')
console.log(`Built ${DIST_FILE} (${(bytes / 1024).toFixed(1)} KB / ${bytes} bytes)`)
if (bytes >= 10 * 1024 * 1024) {
  throw new Error('Bundle exceeds 10 MiB MCP App limit')
}
