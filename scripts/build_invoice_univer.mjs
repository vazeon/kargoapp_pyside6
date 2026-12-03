import { build } from 'esbuild'
import { mkdir, rm, stat } from 'node:fs/promises'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const projectRoot = resolve(dirname(fileURLToPath(import.meta.url)), '..')
const mainEntry = resolve(projectRoot, 'web/invoice_univer/main.js')
const pdfEntry = resolve(projectRoot, 'web/invoice_univer/pdfmake_entry.js')
const outputDir = resolve(projectRoot, 'tabs/invoice_univer/vendor')
const mainOutput = resolve(outputDir, 'invoice_univer.js')
const pdfOutput = resolve(outputDir, 'invoice_univer_pdf.js')

await mkdir(outputDir, { recursive: true })
await rm(mainOutput, { force: true })
await rm(pdfOutput, { force: true })
await rm(resolve(outputDir, 'invoice_univer.css'), { force: true })

const commonOptions = {
  bundle: true,
  minify: true,
  sourcemap: false,
  target: ['chrome88'],
  platform: 'browser',
  format: 'iife',
  assetNames: 'assets/[name]-[hash]',
  chunkNames: 'chunks/[name]-[hash]',
  loader: {
    '.woff': 'file',
    '.woff2': 'file',
    '.ttf': 'file',
    '.eot': 'file',
    '.png': 'file',
    '.jpg': 'file',
    '.jpeg': 'file',
    '.gif': 'file',
    '.svg': 'dataurl',
  },
  logLevel: 'info',
}

// Main workbook bundle: Univer + spreadsheet features + lightweight page layout.
// PDFMake and its embedded font VFS are intentionally excluded from this bundle.
await build({
  ...commonOptions,
  entryPoints: [mainEntry],
  outfile: mainOutput,
})

// Separate PDF renderer bundle, requested by main.js only on the first PDF export.
await build({
  ...commonOptions,
  entryPoints: [pdfEntry],
  outfile: pdfOutput,
})

const mainSize = (await stat(mainOutput)).size
const pdfSize = (await stat(pdfOutput)).size
console.log('Univer Invoice bundles selesai dibuat:')
console.log(`  spreadsheet: ${(mainSize / 1024 / 1024).toFixed(2)} MB (dimuat saat membuka Invoice)`)
console.log(`  PDFMake:     ${(pdfSize / 1024 / 1024).toFixed(2)} MB (dimuat hanya saat ekspor PDF)`)
