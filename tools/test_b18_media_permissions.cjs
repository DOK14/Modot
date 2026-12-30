// Exercise the installed Electron callbacks without launching a graphical application.
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { pathToFileURL } = require('node:url')
const vm = require('node:vm')
const desktop = path.join(__dirname, '../desktop')
const source = fs.readFileSync(path.join(desktop, 'main.js'), 'utf8')
const local = pathToFileURL(path.join(desktop, 'renderer-v2/dist/index.html')).href
const main = { getURL: () => local }
let check, request
const defaultSession = {
  setPermissionCheckHandler(fn) { check = fn },
  setPermissionRequestHandler(fn) { request = fn },
}
vm.runInNewContext(source.slice(source.indexOf('function isLocalModotRendererUrl'),
  source.indexOf('\n}', source.indexOf('function installMediaPermissionHandlers')) + 2)
  + '\ninstallMediaPermissionHandlers()', {
  path, __dirname: desktop, process: { platform: 'win32' }, require, URL,
  session: { defaultSession }, win: { isDestroyed: () => false, webContents: main },
})
const audio = { mediaTypes: ['audio'], isMainFrame: true }
for (const permission of ['media', 'clipboard-read', 'clipboard-sanitized-write', 'fullscreen']) {
  assert.equal(check(main, permission, 'file://', audio), true)
  assert.equal(check(main, permission, 'https://example.invalid', audio), false)
  assert.equal(check(main, permission, 'file://', { ...audio, isMainFrame: false }), false)
  let decision
  request(main, permission, result => { decision = result }, { ...audio, requestingUrl: local })
  assert.equal(decision, true)
  request(main, permission, result => { decision = result }, { ...audio, requestingUrl: 'https://example.invalid' })
  assert.equal(decision, false)
}
for (const permission of ['media', 'geolocation', 'videoCapture']) {
  assert.equal(check(main, permission, 'file://', { mediaTypes: ['audio', 'video'] }), false)
}
console.log('Electron permission callbacks OK')
