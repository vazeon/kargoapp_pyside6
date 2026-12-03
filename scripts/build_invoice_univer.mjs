import { build } from 'esbuild'
import {
  mkdir, mkdtemp, rename, rm, stat, access,
} from 'node:fs/promises'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const projectRoot = resolve(dirname(fileURLToPath(import.meta.url)), '..')
const mainEntry = resolve(projectRoot, 'web/invoice_univer/main.js')
const pdfEntry = resolve(projectRoot, 'web/invoice_univer/pdfmake_entry.js')
const outputDir = resolve(projectRoot, 'tabs/invoice_univer/vendor')
const outputParent = dirname(outputDir)

await mkdir(outputParent, { recursive: true })

// Build everything beside the active vendor directory. A failed esbuild run
// must never delete the last working bundle used by the installed Kargo app.
const stageDir = await mkdtemp(resolve(outputParent, '.invoice_univer_build_'))
const backupDir = resolve(
  outputParent,
  `.invoice_univer_vendor_backup_${process.pid}_${Date.now()}`,
)
let previousMoved = false
let stageCommitted = false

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

try {
  // Spreadsheet bundle: Univer and lightweight page-break layout only.
  await build({
    ...commonOptions,
    entryPoints: [mainEntry],
    outfile: resolve(stageDir, 'invoice_univer.js'),
  })

  // PDFMake and its font VFS are loaded by main.js only on first PDF export.
  await build({
    ...commonOptions,
    entryPoints: [pdfEntry],
    outfile: resolve(stageDir, 'invoice_univer_pdf.js'),
  })

  const mainSize = (await stat(resolve(stageDir, 'invoice_univer.js'))).size
  const pdfSize = (await stat(resolve(stageDir, 'invoice_univer_pdf.js'))).size
  await stat(resolve(stageDir, 'invoice_univer.css'))

  // Commit as a directory swap. If Windows refuses to move a file currently
  // held by WebEngine, keep the existing vendor directory intact and report
  // the failure rather than leaving Kargo without its previous bundle.
  try {
    await access(outputDir)
    await rename(outputDir, backupDir)
    previousMoved = true
  } catch (error) {
    if (error?.code !== 'ENOENT') throw error
  }

  try {
    await rename(stageDir, outputDir)
    stageCommitted = true
  } catch (error) {
    if (previousMoved) {
      await rename(backupDir, outputDir)
      previousMoved = false
    }
    throw error
  }

  if (previousMoved) {
    try {
      await rm(backupDir, { recursive: true, force: true })
    } catch (cleanupError) {
      // The new output is already committed; a stale backup is safer than
      // reporting a failed build after the new bundles are active.
      console.warn('Bundle baru aktif, tetapi backup lama belum dapat dibersihkan:', cleanupError)
    }
    previousMoved = false
  }

  console.log('Univer Invoice bundles selesai dibuat dan dipasang:')
  console.log(`  spreadsheet: ${(mainSize / 1024 / 1024).toFixed(2)} MB (dimuat saat membuka Invoice)`)
  console.log(`  PDFMake:     ${(pdfSize / 1024 / 1024).toFixed(2)} MB (dimuat hanya saat ekspor PDF)`)
} catch (error) {
  // If the new directory was not committed, the previous output remains.
  if (previousMoved) {
    try {
      await access(outputDir)
    } catch {
      await rename(backupDir, outputDir)
      previousMoved = false
    }
  }
  throw error
} finally {
  if (!stageCommitted) {
    await rm(stageDir, { recursive: true, force: true })
  }
}
