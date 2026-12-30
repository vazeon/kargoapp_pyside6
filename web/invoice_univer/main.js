// web/invoice_univer/main.js

import { createUniver, LocaleType, mergeLocales } from '@univerjs/presets'
import { CommandType, ICommandService, Inject, Injector, Plugin, UniverInstanceType } from '@univerjs/core'
import { ContextMenuGroup, ContextMenuPosition, IMenuManagerService, MenuItemType } from '@univerjs/ui'
import { Observable } from 'rxjs'
import { calculateInvoicePagePlan } from './invoice_layout.js'
import { UniverSheetsCorePreset } from '@univerjs/preset-sheets-core'
import UniverPresetSheetsCoreIdID from '@univerjs/preset-sheets-core/locales/id-ID'
import '@univerjs/preset-sheets-core/lib/index.css'

// Optional open-source Univer Sheets presets. These extend the native ribbon,
// menus and context menus; Kargo does not recreate their UI.
import { UniverSheetsFilterPreset } from '@univerjs/preset-sheets-filter'
import UniverPresetSheetsFilterIdID from '@univerjs/preset-sheets-filter/locales/id-ID'
import '@univerjs/preset-sheets-filter/lib/index.css'

import { UniverSheetsSortPreset } from '@univerjs/preset-sheets-sort'
import UniverPresetSheetsSortIdID from '@univerjs/preset-sheets-sort/locales/id-ID'
import '@univerjs/preset-sheets-sort/lib/index.css'

import { UniverSheetsDataValidationPreset } from '@univerjs/preset-sheets-data-validation'
import UniverPresetSheetsDataValidationIdID from '@univerjs/preset-sheets-data-validation/locales/id-ID'
import '@univerjs/preset-sheets-data-validation/lib/index.css'

import { UniverSheetsConditionalFormattingPreset } from '@univerjs/preset-sheets-conditional-formatting'
import UniverPresetSheetsConditionalFormattingIdID from '@univerjs/preset-sheets-conditional-formatting/locales/id-ID'
import '@univerjs/preset-sheets-conditional-formatting/lib/index.css'

import { UniverSheetsFindReplacePreset } from '@univerjs/preset-sheets-find-replace'
import UniverPresetSheetsFindReplaceIdID from '@univerjs/preset-sheets-find-replace/locales/id-ID'
import '@univerjs/preset-sheets-find-replace/lib/index.css'

import { UniverSheetsHyperLinkPreset } from '@univerjs/preset-sheets-hyper-link'
import UniverPresetSheetsHyperLinkIdID from '@univerjs/preset-sheets-hyper-link/locales/id-ID'
import '@univerjs/preset-sheets-hyper-link/lib/index.css'

import { UniverSheetsTablePreset } from '@univerjs/preset-sheets-table'
import UniverPresetSheetsTableIdID from '@univerjs/preset-sheets-table/locales/id-ID'
import '@univerjs/preset-sheets-table/lib/index.css'

import { UniverSheetsDrawingPreset } from '@univerjs/preset-sheets-drawing'
import UniverPresetSheetsDrawingIdID from '@univerjs/preset-sheets-drawing/locales/id-ID'
import '@univerjs/preset-sheets-drawing/lib/index.css'

import { UniverSheetsNotePreset } from '@univerjs/preset-sheets-note'
import UniverPresetSheetsNoteIdID from '@univerjs/preset-sheets-note/locales/id-ID'
import '@univerjs/preset-sheets-note/lib/index.css'

import { UniverSheetsThreadCommentPreset } from '@univerjs/preset-sheets-thread-comment'
import UniverPresetSheetsThreadCommentIdID from '@univerjs/preset-sheets-thread-comment/locales/id-ID'
import '@univerjs/preset-sheets-thread-comment/lib/index.css'

let univer = null
let univerAPI = null
let workbook = null
let worksheet = null
// Previous active sheet ID helps native SheetCreated handling regardless of
// whether Univer emits ActiveSheetChanged before or after SheetCreated.
let previousActiveSheetId = ''
let bridge = null
let locked = false
let programmaticChange = false
let applyingMeasurementVisibility = false
let snapshotTimer = null
let eventDisposables = []
let lastColumnKeys = []
// Avoid issuing redundant border-format commands on every workbook snapshot.
const invoiceTableBorderSignatures = new Map()
// Preserve Kargo row identity when native Univer sorting moves spreadsheet rows.
let lastBridgeRows = []
let sheetMetaById = {}
let lastModelPayload = null
let suppressSheetCreatedEvent = false
// Prevent a system-assigned invoice name from being treated as a user edit.
let pendingSystemSheetRenames = new Map()

// Kargo Page Break Preview. The same pagination calculator is shared with
// pdfmake so editor guides and the generated PDF use one layout definition.
let currentPageSetup = {
  paper_size: 'NCR', orientation: 'landscape', width_mm: 139.7, height_mm: 241.3,
  margins: { top: 4, bottom: 4, left: 4, right: 4 }, scaling: 'actual',
  repeat_header_rows: 1, page_order: 'down_then_over', show_page_breaks: true,
}
let currentInvoicePdfData = { layout_type: 'standard' }
let pageBreakPlan = null
let pageBreakOverlay = null
let pageBreakDrawFrame = 0
let pageBreakResizeObserver = null
let pageBreakObservedCanvas = null
let pageBreakListenersReady = false
let kargoPageSetupMenuObserver = null
let invoicePdfExporterPromise = null

function loadInvoicePdfExporter() {
  const existing = window.KargoInvoicePdf
  if (typeof existing?.buildInvoicePdfBlob === 'function') {
    return Promise.resolve(existing)
  }
  if (invoicePdfExporterPromise) return invoicePdfExporterPromise

  invoicePdfExporterPromise = new Promise((resolve, reject) => {
    const script = document.createElement('script')
    script.async = true
    script.src = new URL('vendor/invoice_univer_pdf.js', window.location.href).href
    let settled = false
    let loadTimer = null

    const finish = (error, exporter = null) => {
      if (settled) return
      settled = true
      if (loadTimer !== null) window.clearTimeout(loadTimer)
      script.onload = null
      script.onerror = null
      if (error) {
        script.remove()
        reject(error)
      } else {
        resolve(exporter)
      }
    }

    // The outer PDF request watchdog is 150s. Release the cached promise
    // before it fires so a later user retry can create a fresh script request.
    loadTimer = window.setTimeout(() => {
      finish(new Error('Modul ekspor PDFMake tidak selesai dimuat dalam 55 detik.'))
    }, 55000)

    script.onload = () => {
      const exporter = window.KargoInvoicePdf
      if (typeof exporter?.buildInvoicePdfBlob === 'function') {
        finish(null, exporter)
      } else {
        finish(new Error('Modul ekspor PDF termuat tetapi API KargoInvoicePdf tidak tersedia.'))
      }
    }
    script.onerror = () => finish(new Error('Gagal memuat modul ekspor PDFMake.'))

    try {
      document.head.appendChild(script)
    } catch (error) {
      finish(error instanceof Error ? error : new Error(String(error)))
    }
  }).catch((error) => {
    // Allow retry after a transient local-file/load error or timeout.
    invoicePdfExporterPromise = null
    throw error
  })

  return invoicePdfExporterPromise
}

const APP_VERSION = '1.6.1'

// Spreadsheet viewport: blank cells stay available like a conventional sheet.
// Only rows/columns with model metadata or user-entered content are bridged to Python.
const MIN_SHEET_ROWS = 100
const MIN_SHEET_COLUMNS = 26

function cloneJson(value) {
  try { return JSON.parse(JSON.stringify(value ?? {})) } catch (_) { return {} }
}

function sheetMetaFor(sheet = worksheet) {
  if (!sheet) return {}
  const id = String(sheet.getSheetId?.() || '')
  const rowMeta = sheet.getRowCustomMetadata?.(0) || {}
  const stored = rowMeta.kargoInvoiceMeta
  if (stored && typeof stored === 'object') sheetMetaById[id] = cloneJson(stored)
  return cloneJson(sheetMetaById[id] || {})
}

// Sheet invoice BATAL ditandai teks tab abu-abu miring agar arsip yang
// sudah tidak aktif langsung terlihat beda, tanpa mengubah latar tab.
// Univer tidak punya API warna teks tab, jadi tab-nya ditandai lewat DOM:
// item tab sheet membawa data-id = sheetId.
const BATAL_TAB_TEXT_COLOR = '#9AA0A6'
// Warna latar tab otomatis versi sebelumnya; dibersihkan agar tidak
// tertinggal sebagai pill abu-abu di snapshot lama.
const LEGACY_BATAL_TAB_COLORS = ['#D3D6DB', '#E8EAED']
const batalSheetIds = new Set()
let batalTabStyleObserver = null
let batalTabStyleFrame = 0

function refreshBatalTabStyles() {
  if (typeof document === 'undefined') return
  if (!document.getElementById('kargo-batal-tab-style')) {
    const style = document.createElement('style')
    style.id = 'kargo-batal-tab-style'
    style.textContent = `
      [data-u-comp="slide-tab-item"].kargo-batal-tab {
        color: ${BATAL_TAB_TEXT_COLOR} !important;
        font-style: italic;
      }
    `
    document.head.appendChild(style)
  }
  document
    .querySelectorAll('[data-u-comp="slide-tab-item"][data-id]')
    .forEach((tab) => {
      tab.classList.toggle('kargo-batal-tab', batalSheetIds.has(tab.dataset.id))
    })
}

function scheduleBatalTabStyles() {
  if (batalTabStyleFrame) return
  batalTabStyleFrame = window.requestAnimationFrame(() => {
    batalTabStyleFrame = 0
    refreshBatalTabStyles()
  })
}

function ensureBatalTabStyleObserver() {
  if (batalTabStyleObserver || typeof MutationObserver === 'undefined') return
  // React Univer dapat menggambar ulang tab saat pindah sheet/geser urutan
  // dan menghapus class penanda; observer memasangnya kembali.
  batalTabStyleObserver = new MutationObserver(() => scheduleBatalTabStyles())
  batalTabStyleObserver.observe(document.body, {
    childList: true,
    subtree: true,
    attributes: true,
    attributeFilter: ['class', 'aria-selected', 'data-id'],
  })
}

function applyBatalTabColor(sheet, meta) {
  if (!sheet) return
  const id = String(sheet.getSheetId?.() || '')
  if (!id) return
  if (String(meta?.status || '').toUpperCase() === 'BATAL') batalSheetIds.add(id)
  else batalSheetIds.delete(id)
  try {
    if (LEGACY_BATAL_TAB_COLORS.includes(sheet.getTabColor?.())) {
      // Programmatic: pembersihan warna otomatis bukan edit pengguna,
      // jangan memicu snapshot/dirty.
      const previousProgrammaticState = programmaticChange
      programmaticChange = true
      try {
        sheet.setTabColor?.('')
      } finally {
        programmaticChange = previousProgrammaticState
      }
    }
  } catch (error) {
    console.warn('[Kargo] Unable to clear legacy BATAL tab color', error)
  }
  ensureBatalTabStyleObserver()
  scheduleBatalTabStyles()
}

function setSheetMetaFor(sheet, meta) {
  if (!sheet) return false
  const id = String(sheet.getSheetId?.() || '')
  if (!id) return false
  const value = cloneJson(meta)
  sheetMetaById[id] = value
  applyBatalTabColor(sheet, value)
  try {
    const current = sheet.getRowCustomMetadata?.(0) || {}
    sheet.setRowCustomMetadata(0, { ...current, kargoHeader: true, kargoInvoiceMeta: value })
  } catch (error) {
    console.warn('[Kargo] Unable to attach invoice metadata to sheet', id, error)
  }
  return true
}

function safeCall(name, ...args) {
  // Invoke the QWebChannel proxy as a property call so its receiver remains
  // exactly the registered QObject proxy expected by Qt WebChannel.
  try {
    if (!bridge) {
      console.error(`[Kargo] Bridge ${name} unavailable: channel not initialized`)
      return false
    }
    if (typeof bridge[name] !== 'function') {
      console.error(`[Kargo] Bridge method ${name} unavailable`)
      return false
    }
    bridge[name](...args)
    return true
  } catch (error) {
    console.error(`[Kargo] Bridge ${name} failed`, error)
    return false
  }
}

function newId() {
  if (globalThis.crypto?.randomUUID) return globalThis.crypto.randomUUID().replaceAll('-', '')
  return `kargo_${Date.now()}_${Math.random().toString(36).slice(2, 12)}`
}

function columnName(index) {
  let n = index + 1
  let result = ''
  while (n > 0) {
    const rem = (n - 1) % 26
    result = String.fromCharCode(65 + rem) + result
    n = Math.floor((n - 1) / 26)
  }
  return result
}

function getPageBreakCanvas() {
  const root = document.getElementById('univer-app')
  if (!root) return null

  // Prefer Univer's stable primary worksheet canvas over selection/header canvases.
  const mainCanvas = root.querySelector('#univer-sheet-main-canvas')
    || document.getElementById('univer-sheet-main-canvas')
  if (mainCanvas instanceof HTMLCanvasElement) {
    const rect = mainCanvas.getBoundingClientRect()
    if (rect.width > 180 && rect.height > 140) return mainCanvas
  }

  const candidates = [...root.querySelectorAll('canvas')].map((canvas) => {
    const rect = canvas.getBoundingClientRect()
    const style = window.getComputedStyle(canvas)
    return {
      canvas,
      rect,
      area: rect.width * rect.height,
      visible: style.display !== 'none' && style.visibility !== 'hidden',
    }
  }).filter((item) => item.visible && item.rect.width > 180 && item.rect.height > 140)
  candidates.sort((a, b) => b.area - a.area)
  return candidates[0]?.canvas || null
}

function ensurePageBreakOverlay() {
  const root = document.getElementById('univer-app')
  if (!root) return false

  // createUniver/React may clear the mount node after initialization. Reattach
  // this node on every draw so it cannot remain detached after the first render.
  if (!pageBreakOverlay) {
    pageBreakOverlay = document.createElement('div')
    pageBreakOverlay.className = 'kargo-page-break-overlay'
    Object.assign(pageBreakOverlay.style, {
      position: 'absolute', display: 'none', overflow: 'hidden', pointerEvents: 'none',
      zIndex: '20', boxSizing: 'border-box',
    })
  }

  if (window.getComputedStyle(root).position === 'static') root.style.position = 'relative'
  if (pageBreakOverlay.parentElement !== root) root.appendChild(pageBreakOverlay)
  return true
}

function viewportScrollPixels() {
  try {
    const scroll = worksheet?.getScrollState?.() || {}
    const skeleton = worksheet?.getSkeleton?.()
    const startRow = Math.max(0, Number(scroll.sheetViewStartRow || 0))
    const startColumn = Math.max(0, Number(scroll.sheetViewStartColumn || 0))
    const startCell = skeleton?.getCellWithCoordByIndex?.(startRow, startColumn, false) || {}
    return {
      x: Number(startCell.startX || 0) + Number(scroll.offsetX || 0),
      y: Number(startCell.startY || 0) + Number(scroll.offsetY || 0),
    }
  } catch (error) {
    console.debug('[Kargo] Unable to calculate viewport scroll for page breaks', error)
    return { x: 0, y: 0 }
  }
}

function worksheetCellPosition(rowIndex, columnIndex, scroll) {
  try {
    const address = `${columnName(Math.max(0, Number(columnIndex) || 0))}${Math.max(0, Number(rowIndex) || 0) + 1}`
    const rect = worksheet.getRange(address).getCellRect()
    return { left: Number(rect.left) - scroll.x, top: Number(rect.top) - scroll.y }
  } catch (_) {
    return null
  }
}

function addPageBreakLine(parent, direction, position, start, length) {
  if (!Number.isFinite(position) || !Number.isFinite(start) || !Number.isFinite(length) || length <= 0) return
  const line = document.createElement('div')
  Object.assign(line.style, {
    position: 'absolute', boxSizing: 'border-box', pointerEvents: 'none',
    // Keep page guides subtle like spreadsheet print-break indicators.
    // A single CSS pixel and no shadow prevents the guide from obscuring cells.
    borderColor: 'rgba(37,99,235,.68)', borderStyle: 'dashed', borderWidth: '0',
  })
  if (direction === 'horizontal') {
    line.style.left = `${Math.max(0, start)}px`
    line.style.top = `${position}px`
    line.style.width = `${length}px`
    line.style.height = '0'
    line.style.borderTopWidth = '1px'
  } else {
    line.style.left = `${position}px`
    line.style.top = `${Math.max(0, start)}px`
    line.style.width = '0'
    line.style.height = `${length}px`
    line.style.borderLeftWidth = '1px'
  }
  parent.appendChild(line)
}

function drawPageBreakOverlay() {
  pageBreakDrawFrame = 0
  if (!ensurePageBreakOverlay()) return
  const enabled = currentPageSetup?.show_page_breaks !== false
  if (!worksheet || !pageBreakPlan) {
    pageBreakOverlay.style.display = 'none'
    return
  }
  const root = document.getElementById('univer-app')
  const canvas = getPageBreakCanvas()
  if (!root || !canvas) {
    pageBreakOverlay.style.display = 'none'
    return
  }
  const rootRect = root.getBoundingClientRect()
  const canvasRect = canvas.getBoundingClientRect()
  if (canvasRect.width < 120 || canvasRect.height < 100) {
    pageBreakOverlay.style.display = 'none'
    return
  }

  const left = canvasRect.left - rootRect.left
  const top = canvasRect.top - rootRect.top
  pageBreakOverlay.style.left = `${left}px`
  pageBreakOverlay.style.top = `${top}px`
  pageBreakOverlay.style.width = `${canvasRect.width}px`
  pageBreakOverlay.style.height = `${canvasRect.height}px`
  pageBreakOverlay.style.display = 'block'
  // Replace old guides but keep the status badge as the first child.
  while (pageBreakOverlay.children.length > 0) pageBreakOverlay.removeChild(pageBreakOverlay.lastChild)

  const scroll = viewportScrollPixels()
  const scrollState = worksheet?.getScrollState?.() || {}
  const visibleRange = worksheet?.getVisibleRange?.() || {}
  const visibleRow = Math.max(0, Number(visibleRange.startRow ?? scrollState.sheetViewStartRow ?? 0))
  const visibleColumn = Math.max(0, Number(visibleRange.startColumn ?? scrollState.sheetViewStartColumn ?? 0))
  const gridOrigin = worksheetCellPosition(visibleRow, visibleColumn, scroll)
  const skeleton = worksheet?.getSkeleton?.()
  // Univer's main sheet canvas includes the column-letter and row-number
  // headers. Page-break guides must be clipped to the cell viewport only.
  const rowHeaderWidth = Math.max(0, Number(
    skeleton?.rowHeaderWidthAndMarginLeft ?? skeleton?.rowHeaderWidth ?? 0
  ))
  const columnHeaderHeight = Math.max(0, Number(
    skeleton?.columnHeaderHeightAndMarginTop ?? skeleton?.columnHeaderHeight ?? 0
  ))
  const gridLeft = gridOrigin ? Math.max(rowHeaderWidth, gridOrigin.left) : rowHeaderWidth
  const gridTop = gridOrigin ? Math.max(columnHeaderHeight, gridOrigin.top) : columnHeaderHeight
  const width = canvasRect.width
  const height = canvasRect.height

  // Clip the overlay away from both header bands. This prevents the guides
  // from crossing column letters (A, B, C...) or row numbers.
  pageBreakOverlay.style.clipPath = `inset(${columnHeaderHeight}px 0 0 ${rowHeaderWidth}px)`
  // Page-break lines are drawn only over the grid; no page-count badge is shown.
  if (enabled && gridOrigin) {
    for (const rawRowIndex of (pageBreakPlan.rowBreaks || [])) {
      const rowIndex = Math.max(0, Number(rawRowIndex) || 0)
      // A break before the first visible row is drawn directly below the
      // column-header band; breaks already scrolled above the viewport vanish.
      if (rowIndex < visibleRow) continue
      const point = worksheetCellPosition(rowIndex, visibleColumn, scroll)
      if (!point) continue
      const lineTop = rowIndex === visibleRow
        ? Math.max(columnHeaderHeight, point.top)
        : point.top
      if (lineTop < columnHeaderHeight || lineTop > height) continue
      addPageBreakLine(pageBreakOverlay, 'horizontal', lineTop, gridLeft, width - gridLeft)
    }
    for (const rawColumnIndex of (pageBreakPlan.columnBreaks || [])) {
      const columnIndex = Math.max(0, Number(rawColumnIndex) || 0)
      if (columnIndex < visibleColumn) continue
      const point = worksheetCellPosition(visibleRow, columnIndex, scroll)
      if (!point) continue
      const lineLeft = columnIndex === visibleColumn
        ? Math.max(rowHeaderWidth, point.left)
        : point.left
      if (lineLeft < rowHeaderWidth || lineLeft > width) continue
      addPageBreakLine(pageBreakOverlay, 'vertical', lineLeft, gridTop, height - gridTop)
    }
  }

  if (pageBreakResizeObserver && pageBreakObservedCanvas !== canvas) {
    try { pageBreakResizeObserver.disconnect() } catch (_) { /* Ignore. */ }
    pageBreakObservedCanvas = canvas
    try { pageBreakResizeObserver.observe(canvas) } catch (_) { /* Ignore. */ }
  }
}

function schedulePageBreakDraw() {
  if (pageBreakDrawFrame) return
  pageBreakDrawFrame = window.requestAnimationFrame(() => drawPageBreakOverlay())
}

function refreshPageBreakPlan(snapshot = null) {
  if (!worksheet) return
  try {
    const saved = snapshot || currentSnapshot()
    if (!saved) return
    const source = {
      ...saved,
      custom: { ...(saved.custom || {}), kargoActiveSheetId: worksheet.getSheetId() },
    }
    pageBreakPlan = calculateInvoicePagePlan(source, currentPageSetup || {}, currentInvoicePdfData || null)
  } catch (error) {
    pageBreakPlan = null
    console.warn('[Kargo] Page break calculation failed', error)
  }
  schedulePageBreakDraw()
}

function initializePageBreakOverlay() {
  if (pageBreakListenersReady) return
  pageBreakListenersReady = true
  if (typeof ResizeObserver !== 'undefined') {
    pageBreakResizeObserver = new ResizeObserver(() => schedulePageBreakDraw())
  }
  window.addEventListener('resize', schedulePageBreakDraw, { passive: true })
  window.addEventListener('wheel', schedulePageBreakDraw, { passive: true, capture: true })
  window.addEventListener('scroll', schedulePageBreakDraw, { passive: true, capture: true })
  window.addEventListener('pointerup', schedulePageBreakDraw, { passive: true, capture: true })
  ensurePageBreakOverlay()
}

function parseNumber(value, type) {
  if (typeof value === 'number' && Number.isFinite(value)) {
    if (type === 'currency' || type === 'integer') return Math.round(value)
    return value
  }
  let text = String(value ?? '').trim()
  if (!text || text === '-') return ''
  if (type === 'text' || type === 'date') return text
  text = text.replace(/^Rp\s*/i, '').replace(/\s/g, '')
  if (text.includes(',')) {
    text = text.replace(/\./g, '').replace(',', '.')
  } else if (/^\d{1,3}(\.\d{3})+$/.test(text)) {
    text = text.replace(/\./g, '')
  }
  const parsed = Number(text)
  if (!Number.isFinite(parsed)) return String(value ?? '')
  if (type === 'currency' || type === 'integer') return Math.round(parsed)
  return parsed
}

function cellDataValue(cell, type) {
  if (!cell) return ''
  let value = cell.v
  if (value === undefined || value === null) value = ''
  if (type === 'currency' && typeof value === 'number') return Math.round(value)
  if (type === 'integer' && typeof value === 'number') return Math.round(value)
  return value
}

const ACCOUNTING_CURRENCY_FORMAT = '"Rp"#,##0_);[Red]("Rp"#,##0)'
const STANDARD_CURRENCY_FORMAT = '"Rp" #,##0'

function isAccountingCurrencyColumn(column) {
  if (String(column?.type ?? column?.kargoType ?? '').toLowerCase() !== 'currency') {
    return false
  }
  const title = String(column?.title ?? column?.kargoTitle ?? '').trim()
  return /^(ONGKIR|TARIF)\b/i.test(title)
}

function getInvoiceCurrencyFormat(column) {
  return isAccountingCurrencyColumn(column)
    ? ACCOUNTING_CURRENCY_FORMAT
    : STANDARD_CURRENCY_FORMAT
}

function applyAccountingFormatToSheet(sheet) {
  if (!sheet) return
  const snapshot = sheet.getSheet?.().getSnapshot?.() || {}
  const rowCount = Math.max(2, Number(snapshot.rowCount || MIN_SHEET_ROWS))
  const columnCount = Math.max(0, Number(snapshot.columnCount || 0))

  for (let column = 0; column < columnCount; column += 1) {
    const metadata = sheet.getColumnCustomMetadata?.(column) || {}
    const header = snapshot.cellData?.[0]?.[column]?.v
    const descriptor = {
      type: metadata.kargoType,
      title: header ?? metadata.kargoTitle,
    }
    const accounting = isAccountingCurrencyColumn(descriptor)
    if (metadata.kargoAccounting !== accounting) {
      sheet.setColumnCustomMetadata?.(column, {
        ...metadata,
        kargoAccounting: accounting,
      })
    }
    if (!accounting) continue
    sheet.getRange(
      `${columnName(column)}2:${columnName(column)}${rowCount}`,
    ).setNumberFormat(ACCOUNTING_CURRENCY_FORMAT)
  }
}

const MEASUREMENT_COLUMN_KEYS = new Set(['package', 'quantity', 'weight', 'volume'])
const MEASUREMENT_ZERO_HIDDEN_INTEGER_FORMAT = '#,##0;-#,##0;;@'
// General, bukan '#,##0.##': pola desimal itu menampilkan koma di akhir
// untuk nilai bulat pada locale id-ID (77 tampil "77,").
const MEASUREMENT_ZERO_HIDDEN_DECIMAL_FORMAT = 'General;-General;;@'

function isMeasurementColumnKey(value) {
  return MEASUREMENT_COLUMN_KEYS.has(String(value || '').trim().toLowerCase())
}

function measurementNumberFormat(key, type) {
  if (!isMeasurementColumnKey(key)) return ''
  if (type === 'integer') return MEASUREMENT_ZERO_HIDDEN_INTEGER_FORMAT
  // Some templates intentionally keep BERAT/QTY as text. Applying a numeric
  // zero section still protects numeric/formula values without altering text.
  return MEASUREMENT_ZERO_HIDDEN_DECIMAL_FORMAT
}

function applyMeasurementNumberFormatsToSheet(sheet) {
  if (!sheet) return
  const snapshot = sheet.getSheet?.().getSnapshot?.() || {}
  const rowCount = Math.max(2, Number(snapshot.rowCount || MIN_SHEET_ROWS))
  const columnCount = Math.max(0, Number(snapshot.columnCount || 0))
  for (let column = 0; column < columnCount; column += 1) {
    const metadata = sheet.getColumnCustomMetadata?.(column) || {}
    const pattern = measurementNumberFormat(metadata.kargoKey, metadata.kargoType)
    if (!pattern) continue
    sheet.getRange(`${columnName(column)}2:${columnName(column)}${rowCount}`).setNumberFormat(pattern)
  }
}

function applyNoColumnAlignment(sheet) {
  // Kolom NO default rata tengah.
  if (!sheet) return
  const snapshot = sheet.getSheet?.().getSnapshot?.() || {}
  const rowCount = Math.max(2, Number(snapshot.rowCount || MIN_SHEET_ROWS))
  const columnCount = Math.max(0, Number(snapshot.columnCount || 0))
  for (let column = 0; column < columnCount; column += 1) {
    const metadata = sheet.getColumnCustomMetadata?.(column) || {}
    if (String(metadata.kargoKey || '').trim().toLowerCase() !== 'no') continue
    sheet.getRange(`${columnName(column)}2:${columnName(column)}${rowCount}`)
      .setHorizontalAlignment('center')
  }
}

function isZeroMeasurementPlaceholder(value) {
  if (value === undefined || value === null || String(value).trim() === '') return false
  if (typeof value === 'number') return Number.isFinite(value) && Math.abs(value) <= 1e-9
  const parsed = parseNumber(value, 'decimal')
  return typeof parsed === 'number' && Number.isFinite(parsed) && Math.abs(parsed) <= 1e-9
}

function normalizeMeasurementZeroPlaceholders(workbookSnapshot) {
  const sheets = workbookSnapshot?.sheets
  if (!sheets || typeof sheets !== 'object') return workbookSnapshot

  for (const sheet of Object.values(sheets)) {
    const measurementColumns = Object.entries(sheet?.columnData || {})
      .filter(([, info]) => isMeasurementColumnKey(info?.custom?.kargoKey))
      .map(([column]) => Number(column))
      .filter((column) => Number.isInteger(column) && column >= 0)
    if (!measurementColumns.length) continue

    for (const rowCells of Object.values(sheet.cellData || {})) {
      for (const column of measurementColumns) {
        const cell = rowCells?.[column]
        if (!cell || String(cell.f || '').trim() || cell.p) continue
        if (isZeroMeasurementPlaceholder(cell.v)) cell.v = ''
      }
    }
  }
  return workbookSnapshot
}

function applyMeasurementColumnVisibilityToSnapshot(workbookSnapshot, sheetId = '') {
  const activeSheetId = String(
    sheetId
      || workbookSnapshot?.custom?.kargoActiveSheetId
      || workbookSnapshot?.sheetOrder?.[0]
      || '',
  )
  const sheet = workbookSnapshot?.sheets?.[activeSheetId]
  if (!sheet) return false

  const columnEntries = Object.entries(sheet.columnData || {})
  let weightColumn = -1
  let volumeColumn = -1
  for (const [columnKey, info] of columnEntries) {
    const column = Number(columnKey)
    const key = String(info?.custom?.kargoKey || '').trim().toLowerCase()
    if (key === 'weight') weightColumn = column
    else if (key === 'volume') volumeColumn = column
  }
  if (weightColumn < 0 || volumeColumn < 0) return false

  let hasWeight = false
  let hasVolume = false
  const rowCount = Math.max(1, Number(sheet.rowCount || 1))
  for (let row = 1; row < rowCount && !(hasWeight && hasVolume); row += 1) {
    const cells = sheet.cellData?.[row] || {}
    if (!hasWeight) hasWeight = hasMeasurementValue(cells[weightColumn]?.v)
    if (!hasVolume) hasVolume = hasMeasurementValue(cells[volumeColumn]?.v)
  }

  // Mirror the editor's established rule without mutating the live workbook:
  // hide only the unused counterpart; keep both columns visible for a blank draft.
  const hideWeight = hasVolume && !hasWeight
  const hideVolume = hasWeight && !hasVolume
  for (const [column, shouldHide] of [[weightColumn, hideWeight], [volumeColumn, hideVolume]]) {
    const info = sheet.columnData[column] || {}
    if (shouldHide) info.hd = 1
    else if (Number(info.hd) === 1) delete info.hd
    sheet.columnData[column] = info
  }
  return true
}

function applyMeasurementColumnVisibilityToAllSnapshots(workbookSnapshot) {
  const sheets = workbookSnapshot?.sheets
  if (!sheets || typeof sheets !== 'object') return workbookSnapshot
  for (const sheetId of Object.keys(sheets)) {
    applyMeasurementColumnVisibilityToSnapshot(workbookSnapshot, sheetId)
  }
  return workbookSnapshot
}

function hasMeasurementValue(value) {
  if (value === undefined || value === null || String(value).trim() === '') return false
  if (typeof value === 'number') return Number.isFinite(value) && Math.abs(value) > 1e-9
  const parsed = parseNumber(value, 'decimal')
  if (typeof parsed === 'number') return Number.isFinite(parsed) && Math.abs(parsed) > 1e-9
  const text = String(value).trim()
  return !['-', '—', '–'].includes(text)
}

function applyMeasurementColumnVisibility(sheet = worksheet) {
  if (!sheet || typeof sheet.getSheet !== 'function') return false
  try {
    const snapshot = sheet.getSheet()?.getSnapshot?.() || {}
    const columnCount = Math.max(0, Number(snapshot.columnCount || 0))
    let weightColumn = -1
    let volumeColumn = -1

    for (let column = 0; column < columnCount; column += 1) {
      const metadata = sheet.getColumnCustomMetadata?.(column) || {}
      const key = String(metadata.kargoKey || '').trim().toLowerCase()
      if (key === 'weight') weightColumn = column
      else if (key === 'volume') volumeColumn = column
    }
    // Only the Standard-style templates containing both measurements need
    // this automatic one-column presentation rule.
    if (weightColumn < 0 || volumeColumn < 0) return false

    let hasWeight = false
    let hasVolume = false
    const rowCount = Math.max(1, Number(snapshot.rowCount || 1))
    for (let row = 1; row < rowCount && !(hasWeight && hasVolume); row += 1) {
      const cells = snapshot.cellData?.[row] || {}
      if (!hasWeight) hasWeight = hasMeasurementValue(cells[weightColumn]?.v)
      if (!hasVolume) hasVolume = hasMeasurementValue(cells[volumeColumn]?.v)
    }

    // Hide only a completely unused measurement column. If both columns have
    // values, keep both visible rather than concealing entered information.
    // An empty draft keeps both columns visible so the user can start either way.
    const hideWeight = hasVolume && !hasWeight
    const hideVolume = hasWeight && !hasVolume
    const isHidden = (column) => Number(snapshot.columnData?.[column]?.hd) === 1
    const previousProgrammaticState = programmaticChange
    const previousLockedState = locked
    const previousApplyingState = applyingMeasurementVisibility
    programmaticChange = true
    applyingMeasurementVisibility = true
    if (previousLockedState) {
      locked = false
      document.body.classList.remove('kargo-locked')
    }
    try {
      if (hideWeight && !isHidden(weightColumn)) sheet.hideColumns(weightColumn, 1)
      else if (!hideWeight && isHidden(weightColumn)) sheet.showColumns(weightColumn, 1)

      if (hideVolume && !isHidden(volumeColumn)) sheet.hideColumns(volumeColumn, 1)
      else if (!hideVolume && isHidden(volumeColumn)) sheet.showColumns(volumeColumn, 1)
    } finally {
      programmaticChange = previousProgrammaticState
      applyingMeasurementVisibility = previousApplyingState
      locked = previousLockedState
      document.body.classList.toggle('kargo-locked', locked)
    }
    return true
  } catch (error) {
    console.warn('[Kargo] Could not auto-adjust Weight/Volume columns:', error)
    return false
  }
}

let measurementVisibilityFrame = 0
function scheduleMeasurementColumnVisibility(sheet = worksheet) {
  if (measurementVisibilityFrame) window.cancelAnimationFrame(measurementVisibilityFrame)
  measurementVisibilityFrame = window.requestAnimationFrame(() => {
    measurementVisibilityFrame = 0
    applyMeasurementColumnVisibility(sheet)
  })
}

function setCellValue(sheet, row, column, value, type, formula = '') {
  const address = `${columnName(column)}${row + 1}`
  const range = sheet.getRange(address)
  if (formula) {
    range.setFormula(formula)
  } else {
    const metadata = sheet.getColumnCustomMetadata?.(column) || {}
    const normalizedValue = isMeasurementColumnKey(metadata.kargoKey)
      && isZeroMeasurementPlaceholder(value) ? '' : value
    const parsed = parseNumber(normalizedValue, type)
    range.setValue(parsed)
  }
  if (type === 'currency') {
    const metadata = sheet.getColumnCustomMetadata?.(column) || {}
    const accounting = metadata.kargoAccounting === true
      || isAccountingCurrencyColumn({ type, title: metadata.kargoTitle })
    range.setNumberFormat(accounting ? ACCOUNTING_CURRENCY_FORMAT : STANDARD_CURRENCY_FORMAT)
  } else {
    const metadata = sheet.getColumnCustomMetadata?.(column) || {}
    const measurementFormat = measurementNumberFormat(metadata.kargoKey, type)
    if (measurementFormat) range.setNumberFormat(measurementFormat)
    else if (type === 'decimal') range.setNumberFormat('General')
    else if (type === 'integer') range.setNumberFormat('#,##0')
  }
}

function clearEvents() {
  for (const disposable of eventDisposables) {
    try { disposable?.dispose?.() } catch (_) { /* Ignore disposed listeners. */ }
  }
  eventDisposables = []
}

function registerEvents() {
  clearEvents()
  const events = univerAPI?.Event || {}
  const syncEvents = ['SheetValueChanged', 'SheetSkeletonChanged', 'CommandExecuted', 'SheetZoomChanged']
  for (const name of syncEvents) {
    if (events[name]) {
      eventDisposables.push(univerAPI.addEvent(events[name], (params) => {
        // Changing the selected tab is navigation, not an invoice edit. Univer
        // also emits ActiveSheetChanged for this command, which has its own
        // bridge callback; scheduling a second generic snapshot here can make
        // a clean workbook appear modified.
        if (
          name === 'CommandExecuted'
          && String(params?.id || '').toLowerCase() === 'sheet.command.set-worksheet-activate'
        ) return
        if (!applyingMeasurementVisibility) scheduleSnapshot()
        if (name === 'SheetValueChanged' && !programmaticChange) {
          scheduleMeasurementColumnVisibility(worksheet)
        }
        if (name === 'SheetZoomChanged') schedulePageBreakDraw()
      }))
    }
  }
  if (events.Scroll) {
    eventDisposables.push(univerAPI.addEvent(events.Scroll, () => schedulePageBreakDraw()))
  }
  if (events.SelectionChanged) {
    eventDisposables.push(univerAPI.addEvent(events.SelectionChanged, (params) => {
      const selected = []
      for (const item of (params?.selections || [])) {
        const range = item?.range || item
        if (!range) continue
        const top = Number(range.startRow ?? range.start?.row ?? range.startRowIndex ?? 0)
        const bottom = Number(range.endRow ?? range.end?.row ?? top)
        const left = Number(range.startColumn ?? range.start?.column ?? range.startColumnIndex ?? 0)
        const right = Number(range.endColumn ?? range.end?.column ?? left)
        if ([top, bottom, left, right].every(Number.isFinite) && Math.max(top, bottom) >= 1) {
          selected.push({ top: Math.min(top, bottom), bottom: Math.max(top, bottom), left: Math.min(left, right), right: Math.max(left, right) })
        }
      }
      safeCall('selectionChanged', JSON.stringify(selected))
    }))
  }
  if (events.ActiveSheetChanged) {
    eventDisposables.push(univerAPI.addEvent(events.ActiveSheetChanged, (params) => {
      if (!params?.activeSheet) return
      const nextSheet = params.activeSheet
      const nextId = String(nextSheet.getSheetId?.() || '')
      const currentId = String(worksheet?.getSheetId?.() || '')
      if (currentId && currentId !== nextId) previousActiveSheetId = currentId
      worksheet = nextSheet
      // Batalkan snapshot debounce sheet sebelumnya. Snapshot aktivasi
      // di bawah sudah membawa workbook penuh; timer lama yang menyala
      // sesudahnya akan mengemit isi sheet baru sebagai "edit" dan
      // memicu sinkronisasi balik tepat saat user pindah-pindah sheet.
      if (snapshotTimer) {
        clearTimeout(snapshotTimer)
        snapshotTimer = null
      }
      lastBridgeRows = []
      scheduleMeasurementColumnVisibility(worksheet)
      const meta = sheetMetaFor(worksheet)
      locked = ['LUNAS', 'BATAL'].includes(String(meta.status || '').toUpperCase())
      document.body.classList.toggle('kargo-locked', locked)
      emitSnapshot({ activeSheetChanged: true })
      schedulePageBreakDraw()
    }))
  }
  if (events.SheetCreated) {
    eventDisposables.push(univerAPI.addEvent(events.SheetCreated, (params) => {
      const created = params?.worksheet
      if (!created || suppressSheetCreatedEvent) return
      const sheetId = String(created.getSheetId?.() || '')
      if (!sheetId || sheetMetaById[sheetId]) return

      // Univer versions/event paths may emit ActiveSheetChanged either before
      // or after SheetCreated. Resolve the source sheet by identity rather than
      // assuming the global worksheet still points to the previous sheet.
      const currentSheet = worksheet
      const currentId = String(currentSheet?.getSheetId?.() || '')
      const previousSheet = previousActiveSheetId
        ? workbook?.getSheetBySheetId?.(previousActiveSheetId)
        : null
      let sourceSheet = currentId && currentId !== sheetId
        ? currentSheet
        : (previousSheet && String(previousSheet.getSheetId?.() || '') !== sheetId
          ? previousSheet : null)
      if (!sourceSheet) {
        const candidates = (workbook?.getSheets?.() || []).filter((item) =>
          String(item.getSheetId?.() || '') !== sheetId
        )
        sourceSheet = candidates.reverse().find((item) => {
          const meta = sheetMetaFor(item)
          return Boolean(meta && Object.keys(meta).length)
        }) || candidates[candidates.length - 1] || null
      }
      const sourceId = String(sourceSheet?.getSheetId?.() || '')
      const sourcePayload = sourceSheet ? buildBridgePayloadForSheet(sourceSheet) : null
      const baseMeta = sourcePayload?.sheetMeta || sheetMetaFor(sourceSheet) || {}
      const newName = String(created.getSheetName?.() || 'Sheet')
      const newMeta = createDraftInvoiceSheetMeta(baseMeta, newName)
      setSheetMetaFor(created, newMeta)

      // Univer's command guard still reflects the previous active sheet here.
      // Unlock synchronously before initializing a new draft from a LUNAS/BATAL
      // sheet; the previous invoice data itself remains unchanged.
      locked = false
      document.body.classList.remove('kargo-locked')

      const columns = Array.isArray(sourcePayload?.columns) && sourcePayload.columns.length
        ? sourcePayload.columns
        : (Array.isArray(lastModelPayload?.columns) ? lastModelPayload.columns : [])
      const blankPayload = { columns: cloneJson(columns), rows: [], locked: false }
      const previousProgrammaticState = programmaticChange
      let populated = false
      try {
        // Creating the new sheet is a system operation, not a user edit. Avoid
        // intermediate snapshots while its header/column metadata is initialized.
        programmaticChange = true
        populated = !columns.length || populateWorksheetFromModel(created, blankPayload)
      } finally {
        programmaticChange = previousProgrammaticState
      }
      if (columns.length && !populated) {
        console.warn('[Kargo] Native sheet created, but its invoice template could not be copied.')
      }

      // The current active invoice may be LUNAS/BATAL. The new sheet is a
      // separate draft, so unlock only the new active sheet, not the saved one.
      previousActiveSheetId = sourceId
      lastBridgeRows = []
      workbook?.setActiveSheet?.(created)
      worksheet = created
      lastBridgeRows = []
      lastColumnKeys = columns.map((column) => String(column.key || ''))
      lastModelPayload = cloneJson(blankPayload)
      lastModelPayload.locked = false
      // Notify Python again with the fully initialized draft metadata. This
      // second activation snapshot is important when ActiveSheetChanged fired
      // before SheetCreated and initially exposed Univer's blank default meta.
      emitSnapshot({ activeSheetChanged: true })
    }))
  }
  if (events.BeforeSheetDelete) {
    eventDisposables.push(univerAPI.addEvent(events.BeforeSheetDelete, (params) => {
      const target = params?.worksheet
      const meta = sheetMetaFor(target)
      if (String(meta.no_invoice || '').trim()) {
        params.cancel = true
        console.warn('[Kargo] Sheet invoice tersimpan tidak dapat dihapus dari workbook.')
      }
    }))
  }
  if (events.SheetDeleted) {
    eventDisposables.push(univerAPI.addEvent(events.SheetDeleted, (params) => {
      const sheetId = String(params?.sheetId || '')
      if (sheetId) delete sheetMetaById[sheetId]
      scheduleSnapshot()
    }))
  }
  if (events.SheetNameChanged) {
    eventDisposables.push(univerAPI.addEvent(events.SheetNameChanged, (params) => {
      const target = params?.worksheet
      if (!target) return
      const sheetId = String(target.getSheetId?.() || '')
      const newName = String(params?.newName || target.getSheetName?.() || '')
      const expectedSystemName = pendingSystemSheetRenames.get(sheetId)
      if (expectedSystemName) pendingSystemSheetRenames.delete(sheetId)
      const meta = sheetMetaFor(target)
      meta.sheet_name = newName
      setSheetMetaFor(target, meta)
      // The system rename has already been persisted in the same DB transaction.
      // Do not trigger a second dirty/save cycle for this bookkeeping change.
      if (expectedSystemName && expectedSystemName === newName) return
      scheduleSnapshot()
    }))
  }
  if (events.BeforeSheetEditStart) {
    eventDisposables.push(univerAPI.addEvent(events.BeforeSheetEditStart, (event) => {
      if (locked) {
        event.cancel = true
        return
      }
      const row = Number(event?.row ?? event?.range?.startRow ?? -1)
      const column = Number(event?.column ?? event?.range?.startColumn ?? -1)
    }))
  }
  if (events.BeforeCommandExecute) {
    eventDisposables.push(univerAPI.addEvent(events.BeforeCommandExecute, (event) => {
      if (!locked) return
      const id = String(event?.id || '').toLowerCase()
      const isSheetCommand = id.includes('sheet.command') || id.includes('sheet.command.')
      // A paid/cancelled invoice sheet is immutable, but users must still be
      // able to navigate or create a separate draft sheet in the same workbook.
      // Keep all other sheet mutations blocked while a terminal invoice is active.
      const isSheetActivation = /active|activate|switch/.test(id)
      const isInsertSheet = id === 'sheet.command.insert-sheet'
      // Moving a tab changes workbook order only; it does not mutate the
      // invoice contents, so keep this one operation available on LUNAS/BATAL.
      const isSheetReorder = id === 'sheet.command.set-worksheet-order'
      // Warna tab juga kosmetik pengorganisasian workbook; sheet BATAL
      // diberi warna abu-abu otomatis lewat perintah ini.
      const isTabColor = id === 'sheet.command.set-tab-color'
      // Format angka/style diterapkan programmatic saat restore/sinkron
      // (mis. format koli/berat/kubik tanpa koma menggantung). Restore
      // berjalan asinkron dan bisa tiba sesudah mode Lihat aktif, jadi
      // perintah kosmetik ini tidak boleh ikut terblokir; snapshot tetap
      // terblokir sehingga perubahan format manual tidak tersimpan.
      const isCosmeticFormat = id.includes('numfmt') || id.includes('set-style')
        || id.includes('set-border') || id.includes('alignment')
        || id.includes('set-font') || id.includes('set-background')
      if (isSheetCommand && !isSheetActivation && !isInsertSheet && !isSheetReorder && !isTabColor && !isCosmeticFormat) event.cancel = true
    }))
  }
}

function scheduleSnapshot() {
  if (programmaticChange || locked) return
  if (snapshotTimer) clearTimeout(snapshotTimer)
  snapshotTimer = setTimeout(() => {
    snapshotTimer = null
    emitSnapshot()
  }, 140)
}

function currentSnapshot() {
  if (!workbook || !worksheet) return null
  try {
    const saved = workbook.save()
    if (!saved || typeof saved !== 'object') return null
    const sheetMeta = {}
    for (const sheet of (workbook.getSheets?.() || [])) {
      const id = String(sheet.getSheetId?.() || '')
      if (id) sheetMeta[id] = sheetMetaFor(sheet)
    }
    saved.custom = {
      ...(saved.custom && typeof saved.custom === 'object' ? saved.custom : {}),
      kargoInvoiceSheets: sheetMeta,
      kargoActiveSheetId: String(worksheet.getSheetId?.() || ''),
    }
    return saved
  } catch (error) {
    console.error('[Kargo] Unable to save Univer snapshot', error)
    return null
  }
}

function buildBridgePayload() {
  if (!worksheet) return null
  const previousProgrammaticState = programmaticChange
  programmaticChange = true
  try {
  let sheetSnapshot = worksheet.getSheet().getSnapshot()
  const physicalRowCount = Math.max(1, Number(sheetSnapshot.rowCount || 1))
  const physicalColumnCount = Math.max(1, Number(sheetSnapshot.columnCount || 1))
  const hasCellContent = (cell) => {
    if (!cell) return false
    if (String(cell.f || '').trim()) return true
    const value = cell.v
    return value !== undefined && value !== null && String(value).trim() !== ''
  }

  // Ignore the empty canvas when syncing to Python. A column becomes part of
  // the invoice model when it has a model key, a header, or cell content.
  let lastActiveColumn = -1
  for (let column = 0; column < physicalColumnCount; column += 1) {
    const meta = worksheet.getColumnCustomMetadata(column) || {}
    let active = Boolean(meta.kargoKey)
      || hasCellContent(sheetSnapshot.cellData?.[0]?.[column])
    if (!active) {
      for (let row = 1; row < physicalRowCount; row += 1) {
        if (hasCellContent(sheetSnapshot.cellData?.[row]?.[column])) {
          active = true
          break
        }
      }
    }
    if (active) lastActiveColumn = column
  }
  const columnCount = Math.max(1, lastActiveColumn + 1)

  // Keep model rows (row metadata) and rows containing user data/formulas.
  // Blank viewport rows below the used range are not written into the invoice.
  let lastActiveRow = 0
  for (let row = 1; row < physicalRowCount; row += 1) {
    const rowMeta = worksheet.getRowCustomMetadata(row) || {}
    let active = Boolean(rowMeta.kargoRowId)
    if (!active) {
      for (let column = 0; column < physicalColumnCount; column += 1) {
        if (hasCellContent(sheetSnapshot.cellData?.[row]?.[column])) {
          active = true
          break
        }
      }
    }
    if (active) lastActiveRow = row
  }
  const rowCount = Math.max(2, lastActiveRow + 1)

  // Column custom metadata follows a column when it is moved. A duplicated
  // custom key means a newly inserted column inherited its neighbour's meta.
  const columns = []
  const keys = new Set()
  for (let column = 0; column < columnCount; column += 1) {
    let meta = worksheet.getColumnCustomMetadata(column) || {}
    let key = String(meta.kargoKey || '')
    if (!key || keys.has(key)) {
      key = `custom_${newId()}`
      meta = { kargoKey: key, kargoType: 'text', kargoTitle: `KOLOM ${column + 1}` }
      worksheet.setColumnCustomMetadata(column, meta)
    }
    keys.add(key)
    const headerCell = sheetSnapshot.cellData?.[0]?.[column]
    const titleValue = headerCell?.v
    const title = String(titleValue ?? meta.kargoTitle ?? `KOLOM ${column + 1}`).trim() || `KOLOM ${column + 1}`
    const type = ['text', 'integer', 'decimal', 'currency', 'date'].includes(meta.kargoType) ? meta.kargoType : 'text'
    const width = Number(worksheet.getColumnWidth(column) || meta.kargoWidth || 110)
    columns.push({ key, title, type, width, stretch: Boolean(meta.kargoStretch) })
    const accounting = isAccountingCurrencyColumn({ type, title })
    if (
      meta.kargoTitle !== title
      || meta.kargoType !== type
      || meta.kargoWidth !== width
      || meta.kargoAccounting !== accounting
    ) {
      worksheet.setColumnCustomMetadata(column, {
        ...meta,
        kargoKey: key,
        kargoTitle: title,
        kargoType: type,
        kargoWidth: width,
        kargoAccounting: accounting,
      })
    }
  }
  lastColumnKeys = columns.map((item) => item.key)

  // The NO column auto-generates in the Python model, but the user may
  // edit or delete a number manually, and continuation rows of a
  // multi-row Resi stay blank. Never renumber here: snapshot values go
  // to Python as-is, and Python pushes corrections back via refresh.
  const noColumnIndex = columns.findIndex((column) => column.key === 'no')

  const rows = []
  const rowTokens = []
  const seenRows = new Set()
  const rowRecords = []
  const resiColumnIndex = columns.findIndex((column) => column.key === 'resi')

  // Capture row signatures before building the bridge payload. A stable Resi
  // is preferred; manual rows without Resi use visible transaction content.
  // Exclude the automatic NO column: it is re-numbered after a native sort, so
  // including it would make every moved row look like a different record and
  // could detach source-Resi metadata from the sorted row.
  for (let row = 1; row < rowCount; row += 1) {
    const rowCells = []
    for (let column = 0; column < columnCount; column += 1) {
      if (column === noColumnIndex) continue
      const cell = sheetSnapshot.cellData?.[row]?.[column]
      rowCells.push({
        key: columns[column]?.key || String(column),
        value: cellDataValue(cell, columns[column].type),
        formula: String(cell?.f || ''),
      })
    }
    const resiValue = resiColumnIndex >= 0
      ? String(sheetSnapshot.cellData?.[row]?.[resiColumnIndex]?.v ?? '').trim().toUpperCase()
      : ''
    const signature = resiValue
      ? `resi:${resiValue}`
      : `row:${JSON.stringify(rowCells)}`
    rowRecords.push({ row, signature })
  }

  // Reassign row tokens only when current rows form an unambiguous permutation
  // of the previous snapshot. This protects Resi source metadata during a
  // native Sort operation without guessing after an actual cell edit.
  if (lastBridgeRows.length === rowRecords.length && rowRecords.length > 0) {
    const previousBySignature = new Map()
    let previousUnique = true
    for (const record of lastBridgeRows) {
      if (previousBySignature.has(record.signature)) {
        previousUnique = false
        break
      }
      previousBySignature.set(record.signature, record.id)
    }
    const currentSignatures = new Set(rowRecords.map((record) => record.signature))
    const currentUnique = currentSignatures.size === rowRecords.length
    const sameMembers = previousUnique && currentUnique
      && rowRecords.every((record) => previousBySignature.has(record.signature))
    if (sameMembers) {
      for (const record of rowRecords) {
        const expectedId = previousBySignature.get(record.signature)
        const currentMeta = worksheet.getRowCustomMetadata(record.row) || {}
        if (expectedId && currentMeta.kargoRowId !== expectedId) {
          worksheet.setRowCustomMetadata(record.row, {
            ...currentMeta,
            kargoRowId: expectedId,
          })
        }
      }
    }
  }

  const nextBridgeRows = []
  for (const record of rowRecords) {
    const row = record.row
    let meta = worksheet.getRowCustomMetadata(row) || {}
    let id = String(meta.kargoRowId || '')
    if (!id || seenRows.has(id)) {
      id = newId()
      meta = { ...meta, kargoRowId: id }
      worksheet.setRowCustomMetadata(row, meta)
    }
    seenRows.add(id)
    rowTokens.push(id)
    const cells = {}
    for (let column = 0; column < columnCount; column += 1) {
      const key = columns[column].key
      const cell = sheetSnapshot.cellData?.[row]?.[column]
      let value = cellDataValue(cell, columns[column].type)
      const formula = String(cell?.f || '')
      if (formula && (value === '' || value === null)) {
        try { value = worksheet.getRange(`${columnName(column)}${row + 1}`).getValue() ?? '' } catch (_) { /* Keep empty result. */ }
      }
      cells[key] = { value, formula }
    }
    rows.push({
      id,
      cells,
      hidden: cloneJson(meta.kargoHiddenValues || {}),
      source: meta.kargoSourceResi && typeof meta.kargoSourceResi === 'object'
        ? cloneJson(meta.kargoSourceResi) : null,
    })
    nextBridgeRows.push({ id, signature: record.signature })
  }
  lastBridgeRows = nextBridgeRows
  // Reapply the native ALL/THIN border only when the used table dimensions change.
  // This follows template switches and row/column insertions without formatting the whole blank canvas.
  applyInvoiceTableBorders(worksheet, columns, rows.length)
  let saved = currentSnapshot()
  const activeMeta = sheetMetaFor(worksheet)
  return {
    sheetId: String(worksheet.getSheetId?.() || ''),
    sheetName: String(worksheet.getSheetName?.() || 'Sheet 1'),
    sheetMeta: activeMeta,
    columns,
    rows,
    rowTokens,
    workbook: saved,
  }
  } finally {
    programmaticChange = previousProgrammaticState
  }
}

function buildBridgePayloadForSheet(targetSheet) {
  if (!targetSheet) return null
  const originalSheet = worksheet
  const originalBridgeRows = lastBridgeRows
  const originalColumnKeys = lastColumnKeys
  try {
    worksheet = targetSheet
    // Do not let row-token reconciliation borrow signatures from another sheet.
    lastBridgeRows = []
    return buildBridgePayload()
  } catch (error) {
    console.warn('[Kargo] Unable to capture source sheet for a new invoice draft', error)
    return null
  } finally {
    worksheet = originalSheet
    lastBridgeRows = originalBridgeRows
    lastColumnKeys = originalColumnKeys
  }
}

async function emitSnapshot(options = {}) {
  if (!worksheet || programmaticChange) return
  try {
    // Do not wait for onCalculationResultApplied() here: that API waits for a
    // future formula-result event. Snapshot serialization is also triggered
    // by non-formula changes, so waiting can stall the bridge indefinitely.
    // Univer has already applied the visible result for committed edits; the
    // bridge reads current cell values from the worksheet below.
    if (!worksheet || programmaticChange) return
    const payload = buildBridgePayload()
    if (!payload) return
    if (options?.activeSheetChanged) payload.activeSheetChanged = true
    const json = JSON.stringify(payload)
    safeCall('sheetSnapshotChanged', json)
    safeCall('snapshotAvailable', json)
    refreshPageBreakPlan(payload.workbook)
  } catch (error) {
    console.error('[Kargo] Failed to serialize sheet', error)
    safeCall('webError', String(error?.stack || error))
  }
}

function registerColumnMetadata(sheet, columns) {
  const metadata = {}
  columns.forEach((column, index) => {
    metadata[index] = {
      kargoKey: String(column.key),
      kargoTitle: String(column.title),
      kargoType: String(column.type || 'text'),
      kargoWidth: Number(column.width || 110),
      kargoStretch: Boolean(column.stretch),
      kargoAccounting: isAccountingCurrencyColumn(column),
    }
  })
  sheet.setColumnCustom(metadata)
}

function registerRowMetadata(sheet, rows) {
  const metadata = {}
  rows.forEach((row, index) => {
    metadata[index + 1] = {
      kargoRowId: String(row.id || newId()),
      kargoHiddenValues: cloneJson(row.hidden || {}),
      kargoSourceResi: row.source && typeof row.source === 'object' ? cloneJson(row.source) : null,
    }
  })
  sheet.setRowCustom(metadata)
  const headerMeta = sheet.getRowCustomMetadata?.(0) || {}
  sheet.setRowCustomMetadata(0, { ...headerMeta, kargoHeader: true })
}

function multiRowResiGroups(sheet, dataRowCount) {
  // Grup baris rincian satu Resi: baris data berurutan dengan source Resi
  // sama dan detail_urutan terisi. Mengembalikan rentang baris sheet
  // (1-based, header di baris 1) untuk grup berisi lebih dari satu baris.
  const groups = []
  let current = null
  for (let dataRow = 0; dataRow < dataRowCount; dataRow += 1) {
    const meta = sheet.getRowCustomMetadata?.(dataRow + 1) || {}
    const source = meta.kargoSourceResi
    const key = source && typeof source === 'object'
      && String(source.no_resi || '').trim()
      && source.detail_urutan !== undefined && source.detail_urutan !== null
      ? `${String(source.no_resi).trim().toUpperCase()}|${String(source.kode_cabang || '').trim().toUpperCase()}`
      : ''
    if (key && current && current.key === key) {
      current.end = dataRow + 2
    } else {
      if (current && current.end > current.start) groups.push(current)
      current = key ? { key, start: dataRow + 2, end: dataRow + 2 } : null
    }
  }
  if (current && current.end > current.start) groups.push(current)
  return groups
}

function applyInvoiceTableBorders(sheet, columns, dataRowCount = 0, force = false) {
  if (!sheet || !Array.isArray(columns) || !columns.length) return false
  const borderTypes = univerAPI?.Enum?.BorderType || {}
  const borderType = borderTypes.ALL
  const borderStyle = univerAPI?.Enum?.BorderStyleTypes?.THIN
  const noBorderStyle = univerAPI?.Enum?.BorderStyleTypes?.NONE
  if (borderType === undefined || borderStyle === undefined || noBorderStyle === undefined) return false

  const sheetId = String(sheet.getSheetId?.() || '')
  const lastRow = Math.max(1, Math.trunc(Number(dataRowCount) || 0) + 1)
  const groups = multiRowResiGroups(sheet, Math.max(0, lastRow - 1))
  const groupSignature = groups.map((group) => `${group.start}-${group.end}`).join(',')
  const signature = `${columns.length}|${lastRow}|${groupSignature}`
  const previous = invoiceTableBorderSignatures.get(sheetId)
  if (!force && previous?.signature === signature) return false

  try {
    // Remove stale border strips when users delete the last row/column.
    if (previous && previous.rowCount > lastRow) {
      const staleRowStart = lastRow + 1
      sheet.getRange(
        `A${staleRowStart}:${columnName(previous.columnCount - 1)}${previous.rowCount}`,
      ).setBorder(borderType, noBorderStyle)
    }
    if (previous && previous.columnCount > columns.length) {
      const staleColumnStart = columnName(columns.length)
      sheet.getRange(
        `${staleColumnStart}1:${columnName(previous.columnCount - 1)}${Math.max(previous.rowCount, lastRow)}`,
      ).setBorder(borderType, noBorderStyle)
    }
    const address = `A1:${columnName(columns.length - 1)}${lastRow}`
    sheet.getRange(address).setBorder(borderType, borderStyle, '#000000')
    // Resi multi-baris: garis horizontal dalam grup dihapus agar blok
    // terbaca satu kesatuan, tetapi border pembatas kolom (vertikal)
    // tetap dipertahankan.
    for (const group of groups) {
      const groupAddress = `A${group.start}:${columnName(columns.length - 1)}${group.end}`
      for (let row = group.start; row < group.end; row += 1) {
        if (borderTypes.BOTTOM !== undefined) {
          sheet.getRange(`A${row}:${columnName(columns.length - 1)}${row}`)
            .setBorder(borderTypes.BOTTOM, noBorderStyle)
        }
        if (borderTypes.TOP !== undefined) {
          sheet.getRange(`A${row + 1}:${columnName(columns.length - 1)}${row + 1}`)
            .setBorder(borderTypes.TOP, noBorderStyle)
        }
      }
      if (borderTypes.OUTSIDE !== undefined) {
        sheet.getRange(groupAddress).setBorder(borderTypes.OUTSIDE, borderStyle, '#000000')
      }
    }
    invoiceTableBorderSignatures.set(sheetId, {
      signature,
      columnCount: columns.length,
      rowCount: lastRow,
    })
    return true
  } catch (error) {
    console.warn('[Kargo] Unable to apply automatic invoice table borders:', error)
    return false
  }
}

function applyInvoiceTableBordersFromSheet(sheet, force = false) {
  if (!sheet || typeof sheet.getSheet !== 'function') return false
  try {
    const snapshot = sheet.getSheet()?.getSnapshot?.() || {}
    const physicalRows = Math.max(1, Number(snapshot.rowCount || 1))
    const physicalColumns = Math.max(1, Number(snapshot.columnCount || 1))
    const hasCellContent = (cell) => {
      if (!cell) return false
      if (String(cell.f || '').trim()) return true
      return cell.v !== undefined && cell.v !== null && String(cell.v).trim() !== ''
    }

    let lastColumn = -1
    for (let column = 0; column < physicalColumns; column += 1) {
      const metadata = sheet.getColumnCustomMetadata?.(column) || {}
      let active = Boolean(metadata.kargoKey)
        || hasCellContent(snapshot.cellData?.[0]?.[column])
      if (!active) {
        for (let row = 1; row < physicalRows; row += 1) {
          if (hasCellContent(snapshot.cellData?.[row]?.[column])) {
            active = true
            break
          }
        }
      }
      if (active) lastColumn = column
    }
    if (lastColumn < 0) return false

    const columns = []
    for (let column = 0; column <= lastColumn; column += 1) {
      const metadata = sheet.getColumnCustomMetadata?.(column) || {}
      const title = snapshot.cellData?.[0]?.[column]?.v ?? metadata.kargoTitle ?? `KOLOM ${column + 1}`
      columns.push({
        key: String(metadata.kargoKey || `legacy_column_${column}`),
        title: String(title),
      })
    }

    let lastDataRow = 0
    for (let row = 1; row < physicalRows; row += 1) {
      const rowMetadata = sheet.getRowCustomMetadata?.(row) || {}
      let active = Boolean(rowMetadata.kargoRowId)
      if (!active) {
        for (let column = 0; column <= lastColumn; column += 1) {
          if (hasCellContent(snapshot.cellData?.[row]?.[column])) {
            active = true
            break
          }
        }
      }
      if (active) lastDataRow = row
    }

    return applyInvoiceTableBorders(sheet, columns, lastDataRow, force)
  } catch (error) {
    console.warn('[Kargo] Unable to inspect invoice table for automatic borders:', error)
    return false
  }
}

function populateWorksheetFromModel(targetSheet, payload) {
  if (!targetSheet) return false
  const columns = Array.isArray(payload?.columns) ? payload.columns : []
  const rows = Array.isArray(payload?.rows) ? payload.rows : []
  const modelColumnCount = Math.max(1, columns.length)
  const modelRowCount = Math.max(2, rows.length + 1)
  const columnCount = Math.max(MIN_SHEET_COLUMNS, modelColumnCount)
  const rowCount = Math.max(MIN_SHEET_ROWS, modelRowCount)
  try {
    targetSheet.clear()
    targetSheet.setRowCount(rowCount)
    targetSheet.setColumnCount(columnCount)
    const matrix = [columns.map((column) => String(column.title || column.key || ''))]
    for (const row of rows) {
      matrix.push(columns.map((column) => {
        const cell = row.cells?.[column.key] || {}
        const value = isMeasurementColumnKey(column.key)
          && isZeroMeasurementPlaceholder(cell.value) ? '' : cell.value
        return parseNumber(value, column.type)
      }))
    }
    targetSheet.getRange(`A1:${columnName(modelColumnCount - 1)}${matrix.length}`).setValues(matrix)
    registerColumnMetadata(targetSheet, columns)
    registerRowMetadata(targetSheet, rows)
    targetSheet.setFrozenRows(1)
    columns.forEach((column, index) => {
      targetSheet.setColumnWidth(index, Number(column.width || 110))
      const measurementFormat = measurementNumberFormat(column.key, column.type)
      if (measurementFormat) {
        targetSheet.getRange(`${columnName(index)}2:${columnName(index)}${rowCount}`).setNumberFormat(measurementFormat)
      } else if (column.type === 'currency') {
        const format = getInvoiceCurrencyFormat(column)
        targetSheet.getRange(`${columnName(index)}2:${columnName(index)}${rowCount}`).setNumberFormat(format)
      } else if (column.type === 'decimal') {
        targetSheet.getRange(`${columnName(index)}2:${columnName(index)}${rowCount}`).setNumberFormat('General')
      } else if (column.type === 'integer') {
        targetSheet.getRange(`${columnName(index)}2:${columnName(index)}${rowCount}`).setNumberFormat('#,##0')
      }
    })
    applyNoColumnAlignment(targetSheet)
    const header = targetSheet.getRange(`A1:${columnName(columnCount - 1)}1`)
    header.setFontWeight('bold')
    header.setHorizontalAlignment('center')
    header.setBackgroundColor('#e7ebf0')
    rows.forEach((row, rowIndex) => {
      columns.forEach((column, columnIndex) => {
        const formula = String(row.cells?.[column.key]?.formula || '')
        if (formula) targetSheet.getRange(`${columnName(columnIndex)}${rowIndex + 2}`).setFormula(formula)
      })
    })
    applyMeasurementColumnVisibility(targetSheet)
    applyInvoiceTableBorders(targetSheet, columns, rows.length, true)
    return true
  } catch (error) {
    console.error('[Kargo] Populate worksheet failed', error)
    return false
  }
}

function createWorkbookFromModel(payload) {
  programmaticChange = true
  lastBridgeRows = []
  try {
    if (workbook?.getId?.()) {
      try { univerAPI.disposeUnit(workbook.getId()) } catch (_) { /* Ignore old workbook. */ }
    }
    const id = `kargo_invoice_${newId()}`
    workbook = univerAPI.createWorkbook({ id, name: 'Invoice Kargo' })
    worksheet = workbook.getActiveSheet()
    previousActiveSheetId = String(worksheet?.getSheetId?.() || '')
    const columns = Array.isArray(payload.columns) ? payload.columns : []
    const rows = Array.isArray(payload.rows) ? payload.rows : []
    if (!populateWorksheetFromModel(worksheet, payload)) throw new Error('Gagal membuat sheet invoice.')
    sheetMetaById = {}
    setSheetMetaFor(worksheet, payload.sheetMeta || {})
    lastModelPayload = cloneJson(payload)
    workbook.setNumfmtLocal?.('id')
    locked = Boolean(payload.locked)
    registerEvents()
    if (locked) document.body.classList.add('kargo-locked')
    else document.body.classList.remove('kargo-locked')
    safeCall('gridReady')
    const snapshotPayload = buildBridgePayload()
    if (snapshotPayload) {
      const json = JSON.stringify({ ...snapshotPayload, activeSheetChanged: true })
      safeCall('sheetSnapshotChanged', json)
      safeCall('snapshotAvailable', json)
      refreshPageBreakPlan(snapshotPayload.workbook)
    }
  } finally {
    programmaticChange = false
  }
}

function syncWorkbookFromModel(payload) {
  if (!worksheet) {
    createWorkbookFromModel(payload)
    return
  }
  // Payload model Python hanya mewakili satu sheet. runJavaScript
  // asinkron, jadi payload sheet lama dapat tiba setelah user berpindah
  // sheet; menulisnya ke worksheet aktif baru membuat kedua sheet sama.
  // Payload basi dibuang: isi sheet asalnya sudah benar di Univer.
  const targetSheetId = String(payload?.sheetId || '')
  const activeSheetId = String(worksheet.getSheetId?.() || '')
  if (targetSheetId && activeSheetId && targetSheetId !== activeSheetId) {
    emitSnapshot({ activeSheetChanged: true })
    return
  }
  const columns = Array.isArray(payload.columns) ? payload.columns : []
  const rows = Array.isArray(payload.rows) ? payload.rows : []
  const oldData = worksheet.getSheet().getSnapshot()
  const oldColumns = Number(oldData.columnCount || 0)
  const oldRows = Number(oldData.rowCount || 0)
  const keys = columns.map((column) => String(column.key))
  const sameKeys = keys.length === lastColumnKeys.length && keys.every((key, index) => key === lastColumnKeys[index])
  const targetColumns = Math.max(MIN_SHEET_COLUMNS, columns.length)
  if (!sameKeys || oldColumns !== targetColumns) {
    programmaticChange = true
    try {
      if (!populateWorksheetFromModel(worksheet, payload)) throw new Error('Gagal memperbarui struktur sheet aktif.')
      lastBridgeRows = []
      lastModelPayload = cloneJson(payload)
      const snapshotPayload = buildBridgePayload()
      if (snapshotPayload) {
        safeCall('snapshotAvailable', JSON.stringify(snapshotPayload))
        refreshPageBreakPlan(snapshotPayload.workbook)
      }
    } finally {
      programmaticChange = false
    }
    return
  }
  const metadataMismatch = columns.some((column, columnIndex) => {
    const meta = worksheet.getColumnCustomMetadata(columnIndex) || {}
    return meta.kargoKey !== column.key
  })
  if (metadataMismatch) {
    programmaticChange = true
    try {
      if (!populateWorksheetFromModel(worksheet, payload)) throw new Error('Gagal menyelaraskan metadata sheet aktif.')
      lastBridgeRows = []
      lastModelPayload = cloneJson(payload)
      const snapshotPayload = buildBridgePayload()
      if (snapshotPayload) {
        safeCall('snapshotAvailable', JSON.stringify(snapshotPayload))
        refreshPageBreakPlan(snapshotPayload.workbook)
      }
    } finally {
      programmaticChange = false
    }
    return
  }
  programmaticChange = true
  try {
    // A Python-side row count change is uncommon (the normal insert/delete
    // path is performed inside Univer). Resize without replacing the
    // workbook so existing merge ranges and formatting are retained.
    const targetRows = Math.max(MIN_SHEET_ROWS, rows.length + 1)
    if (oldRows !== targetRows) worksheet.setRowCount(targetRows)
    columns.forEach((column, columnIndex) => {
      const headerAddress = `${columnName(columnIndex)}1`
      const currentHeader = oldData.cellData?.[0]?.[columnIndex]?.v ?? ''
      const desiredHeader = String(column.title || column.key)
      if (String(currentHeader) !== desiredHeader) worksheet.getRange(headerAddress).setValue(desiredHeader)
      for (let rowIndex = 0; rowIndex < rows.length; rowIndex += 1) {
        const cell = rows[rowIndex].cells?.[column.key] || {}
        const currentCell = oldData.cellData?.[rowIndex + 1]?.[columnIndex] || {}
        const currentFormula = String(currentCell.f || '')
        const desiredFormula = String(cell.formula || '')
        const desiredValue = parseNumber(cell.value, column.type)
        const sameValue = (currentCell.v ?? '') === (desiredValue ?? '')
          || (typeof currentCell.v === 'number' && typeof desiredValue === 'number' && currentCell.v === desiredValue)
        if (currentFormula !== desiredFormula || (!desiredFormula && !sameValue)) {
          setCellValue(worksheet, rowIndex + 1, columnIndex, cell.value, column.type, desiredFormula)
        }
      }
    })
    // A fixed-size canvas often remains at 100 rows, so setRowCount() alone
    // does not remove rows deleted by a Python-side reset/template operation.
    // Clear stale values and Kargo row metadata explicitly; otherwise the next
    // workbook capture can resurrect deleted invoice lines from the old canvas.
    const lastExistingDataIndex = Math.min(oldRows, targetRows) - 2
    for (let rowIndex = rows.length; rowIndex <= lastExistingDataIndex; rowIndex += 1) {
      const physicalRowIndex = rowIndex + 1
      for (let columnIndex = 0; columnIndex < columns.length; columnIndex += 1) {
        const currentCell = oldData.cellData?.[physicalRowIndex]?.[columnIndex]
        const hasCellValue = currentCell
          && currentCell.v !== undefined
          && currentCell.v !== null
          && currentCell.v !== ''
        const hasCellFormula = Boolean(String(currentCell?.f || '').trim())
        if (hasCellValue || hasCellFormula) {
          setCellValue(
            worksheet,
            physicalRowIndex,
            columnIndex,
            '',
            columns[columnIndex]?.type || 'text',
            '',
          )
        }
      }
      const currentMeta = worksheet.getRowCustomMetadata(physicalRowIndex) || {}
      const hasKargoRowMetadata = Boolean(currentMeta.kargoRowId)
        || Object.keys(currentMeta.kargoHiddenValues || {}).length > 0
        || Boolean(currentMeta.kargoSourceResi)
      if (hasKargoRowMetadata) {
        worksheet.setRowCustomMetadata(physicalRowIndex, {
          ...currentMeta,
          kargoRowId: '',
          kargoHiddenValues: {},
          kargoSourceResi: null,
        })
      }
    }

    rows.forEach((row, rowIndex) => {
      const current = worksheet.getRowCustomMetadata(rowIndex + 1) || {}
      const desired = {
        kargoRowId: String(row.id || ''),
        kargoHiddenValues: cloneJson(row.hidden || {}),
        kargoSourceResi: row.source && typeof row.source === 'object'
          ? cloneJson(row.source) : null,
      }
      const metadataChanged = current.kargoRowId !== desired.kargoRowId
        || JSON.stringify(current.kargoHiddenValues || {}) !== JSON.stringify(desired.kargoHiddenValues)
        || JSON.stringify(current.kargoSourceResi || null) !== JSON.stringify(desired.kargoSourceResi)
      if (metadataChanged) {
        // setRowCustomMetadata replaces the row metadata object in some Univer
        // builds; merge first so Kargo and third-party metadata are preserved.
        worksheet.setRowCustomMetadata(rowIndex + 1, { ...current, ...desired })
      }
    })
    applyMeasurementColumnVisibility(worksheet)
    lastModelPayload = cloneJson(payload)
    locked = Boolean(payload.locked)
    if (locked) document.body.classList.add('kargo-locked')
    else document.body.classList.remove('kargo-locked')
    const snapshotPayload = buildBridgePayload()
    if (snapshotPayload) {
      safeCall('snapshotAvailable', JSON.stringify(snapshotPayload))
      refreshPageBreakPlan(snapshotPayload.workbook)
    }
  } finally {
    programmaticChange = false
  }
}

function getRestoredSheetRowCount(sheetSnapshot) {
  const physicalRowCount = Math.max(1, Number(sheetSnapshot?.rowCount || 1))
  const cellData = sheetSnapshot?.cellData || {}
  let lastUsedRow = 0

  // Keep rows that contain an actual value or formula. Do not mistake the
  // old 1,000-row blank canvas for user data when restoring older snapshots.
  for (const [rowKey, rowCells] of Object.entries(cellData)) {
    const rowIndex = Number(rowKey)
    if (!Number.isInteger(rowIndex) || rowIndex < 0 || rowIndex >= physicalRowCount) continue
    if (Object.values(rowCells || {}).some((cell) => {
      if (!cell) return false
      const value = cell.v
      return String(cell.f || '').trim() !== ''
        || (value !== undefined && value !== null && String(value).trim() !== '')
    })) {
      lastUsedRow = Math.max(lastUsedRow, rowIndex)
    }
  }

  // Preserve merged ranges that extend below the default 100-row canvas.
  for (const merge of (sheetSnapshot?.mergeData || [])) {
    const endRow = Number(merge?.endRow ?? merge?.startRow ?? -1)
    if (Number.isInteger(endRow) && endRow >= 0) {
      lastUsedRow = Math.max(lastUsedRow, endRow)
    }
  }

  // Preserve rows carrying Kargo row identity metadata, including intentionally
  // created blank rows that belong to the invoice model.
  if (typeof worksheet?.getRowCustomMetadata === 'function') {
    for (let row = 1; row < physicalRowCount; row += 1) {
      const metadata = worksheet.getRowCustomMetadata(row) || {}
      if (metadata.kargoRowId) lastUsedRow = Math.max(lastUsedRow, row)
    }
  }

  return Math.max(MIN_SHEET_ROWS, lastUsedRow + 1)
}

function restoreWorkbook(snapshot, sheetsMetadata = []) {
  if (!snapshot || typeof snapshot !== 'object') return
  normalizeMeasurementZeroPlaceholders(snapshot)
  // Prepare hidden-column flags on the detached snapshot before Univer is
  // created. This avoids emitting live hide/show commands during clean restore.
  applyMeasurementColumnVisibilityToAllSnapshots(snapshot)
  programmaticChange = true
  lastBridgeRows = []
  try {
    if (workbook?.getId?.()) {
      try { univerAPI.disposeUnit(workbook.getId()) } catch (_) { /* Ignore old workbook. */ }
    }
    workbook = univerAPI.createWorkbook(snapshot)
    // The previous workbook may have left the UI in a terminal lock state.
    // Restore sheet names before applying the new workbook's active-sheet lock.
    locked = false
    document.body.classList.remove('kargo-locked')
    const snapshotCustom = snapshot.custom && typeof snapshot.custom === 'object' ? snapshot.custom : {}
    sheetMetaById = cloneJson(snapshotCustom.kargoInvoiceSheets || {})
    const restoredSheets = workbook.getSheets?.() || []
    for (const [index, sheetData] of (Array.isArray(sheetsMetadata) ? sheetsMetadata : []).entries()) {
      const targetSheetId = String(sheetData?.sheetId || '')
      // Legacy snapshots predate the persistent Kargo sheet_id. Match the
      // stored sheet metadata by workbook order if its historical ID differs.
      const targetSheet = (targetSheetId ? workbook.getSheetBySheetId(targetSheetId) : null)
        || restoredSheets[index]
      if (!targetSheet) continue
      const actualSheetId = String(targetSheet.getSheetId?.() || '')
      if (actualSheetId && targetSheetId && actualSheetId !== targetSheetId) {
        sheetMetaById[actualSheetId] = cloneJson(sheetData.sheetMeta || {})
      }
      if (sheetData.sheetMeta && typeof sheetData.sheetMeta === 'object') {
        const restoredMeta = cloneJson(sheetData.sheetMeta)
        const canonicalName = String(restoredMeta.sheet_name || '').trim()
        if (canonicalName && String(targetSheet.getSheetName?.() || '') !== canonicalName) {
          try {
            // sheet_id is stable across save/reload; metadata from invoice_header
            // is authoritative when an invoice number was allocated on save.
            targetSheet.setName(canonicalName)
          } catch (error) {
            console.warn('[Kargo] Unable to restore canonical invoice sheet name', canonicalName, error)
          }
        }
        setSheetMetaFor(targetSheet, restoredMeta)
      }
      const rowMetadata = Array.isArray(sheetData.rows) ? sheetData.rows : []
      rowMetadata.forEach((rowData, index) => {
        const current = targetSheet.getRowCustomMetadata?.(index + 1) || {}
        targetSheet.setRowCustomMetadata(index + 1, {
          ...current,
          kargoRowId: String(current.kargoRowId || rowData?.id || newId()),
          kargoHiddenValues: cloneJson(rowData?.hidden || {}),
          kargoSourceResi: rowData?.source && typeof rowData.source === 'object'
            ? cloneJson(rowData.source) : null,
        })
      })
    }
    // Sheet BATAL dari snapshot lama yang belum punya warna tab tetap
    // tampil abu-abu, termasuk yang metadata-nya hanya ada di custom.
    for (const restoredSheet of restoredSheets) {
      applyBatalTabColor(restoredSheet, sheetMetaFor(restoredSheet))
    }
    // Migrate legacy saved Invoice sheets to the native Univer Accounting
    // number format, but only for the dedicated ONGKIR and TARIF columns.
    for (const restoredSheet of restoredSheets) {
      applyAccountingFormatToSheet(restoredSheet)
      applyMeasurementNumberFormatsToSheet(restoredSheet)
      applyNoColumnAlignment(restoredSheet)
      applyInvoiceTableBordersFromSheet(restoredSheet, true)
    }
    const requestedActiveId = String(snapshotCustom.kargoActiveSheetId || '')
    const requestedActive = requestedActiveId ? workbook.getSheetBySheetId(requestedActiveId) : null
    worksheet = requestedActive || restoredSheets[0] || workbook.getActiveSheet()
    previousActiveSheetId = String(worksheet?.getSheetId?.() || '')
    if (requestedActive) workbook.setActiveSheet(requestedActive)
    const activeMeta = sheetMetaFor(worksheet)
    locked = ['LUNAS', 'BATAL'].includes(String(activeMeta.status || '').toUpperCase())
    document.body.classList.toggle('kargo-locked', locked)
    const restoredSheet = worksheet.getSheet().getSnapshot()
    const targetRows = getRestoredSheetRowCount(restoredSheet)
    const restoredRows = Math.max(1, Number(restoredSheet.rowCount || 1))
    const restoredColumns = Math.max(1, Number(restoredSheet.columnCount || 1))
    if (restoredRows !== targetRows) worksheet.setRowCount(targetRows)
    if (restoredColumns < MIN_SHEET_COLUMNS) worksheet.setColumnCount(MIN_SHEET_COLUMNS)
    workbook.setNumfmtLocal?.('id')
    registerEvents()
    safeCall('gridReady')
    const payload = buildBridgePayload()
    if (payload) {
      lastModelPayload = {
        columns: cloneJson(payload.columns || []),
        rows: cloneJson(payload.rows || []),
        locked,
        locale: 'id',
      }
      payload.activeSheetChanged = true
      const json = JSON.stringify(payload)
      safeCall('sheetSnapshotChanged', json)
      safeCall('snapshotAvailable', json)
      refreshPageBreakPlan(payload.workbook)
    }
  } catch (error) {
    console.error('[Kargo] Restore snapshot failed', error)
    safeCall('webError', `Gagal memulihkan tampilan spreadsheet: ${error?.message || error}`)
  } finally {
    programmaticChange = false
  }
}

function captureWorkbookPayload() {
  if (!workbook || !worksheet) return null
  const activeSheetId = String(worksheet.getSheetId?.() || '')
  const originalSheet = worksheet
  const originalRows = lastBridgeRows
  const originalKeys = lastColumnKeys
  const sheets = []
  try {
    for (const sheet of workbook.getSheets?.() || []) {
      worksheet = sheet
      lastBridgeRows = []
      const payload = buildBridgePayload()
      if (!payload) continue
      const meta = sheetMetaFor(sheet)
      sheets.push({
        sheetId: String(sheet.getSheetId?.() || ''),
        sheetName: String(sheet.getSheetName?.() || 'Sheet'),
        sheetMeta: meta,
        columns: payload.columns,
        rows: payload.rows,
        rowTokens: payload.rowTokens,
      })
    }
    worksheet = workbook.getSheetBySheetId(activeSheetId) || originalSheet
    lastBridgeRows = originalRows
    lastColumnKeys = originalKeys
    return JSON.stringify({
      workbookSnapshot: currentSnapshot(),
      activeSheetId,
      sheets,
    })
  } catch (error) {
    worksheet = originalSheet
    lastBridgeRows = originalRows
    lastColumnKeys = originalKeys
    console.error('[Kargo] Capture workbook failed', error)
    return null
  }
}

function createDraftInvoiceSheetMeta(baseMeta = {}, sheetName = 'Sheet') {
  const source = baseMeta && typeof baseMeta === 'object' ? cloneJson(baseMeta) : {}
  return {
    ...source,
    no_invoice: '',
    status: 'DRAFT',
    paid_total: 0,
    subtotal: 0,
    total_akhir: 0,
    source_resi: [],
    created_by_user_id: null,
    created_by_username: '',
    created_by_name: '',
    sheet_name: String(sheetName || 'Sheet'),
    is_new_sheet: true,
  }
}

function addInvoiceSheet(payload) {
  if (!workbook || !payload) return null
  const name = String(payload.sheetName || `Invoice ${workbook.getSheets().length + 1}`)
  const previousLock = locked
  const previousSheetId = String(worksheet?.getSheetId?.() || '')
  try {
    // Kargo can add a new invoice sheet even while the active invoice is locked.
    // The new sheet is a separate draft; the paid sheet remains immutable.
    locked = false
    document.body.classList.remove('kargo-locked')
    suppressSheetCreatedEvent = true
    const sheet = Number.isInteger(payload.index)
      ? workbook.insertSheet(name, { index: Math.max(0, payload.index) })
      : workbook.insertSheet(name)
    suppressSheetCreatedEvent = false
    if (!sheet) {
      locked = previousLock
      document.body.classList.toggle('kargo-locked', locked)
      return null
    }
    const model = {
      columns: Array.isArray(payload.columns) ? payload.columns : [],
      rows: [],
      locked: false,
    }
    const previousProgrammaticState = programmaticChange
    let populated = false
    try {
      programmaticChange = true
      populated = populateWorksheetFromModel(sheet, model)
    } finally {
      programmaticChange = previousProgrammaticState
    }
    if (!populated) {
      locked = previousLock
      document.body.classList.toggle('kargo-locked', locked)
      return null
    }
    const meta = createDraftInvoiceSheetMeta(payload.sheetMeta || {}, name)
    setSheetMetaFor(sheet, meta)
    workbook.setActiveSheet(sheet)
    previousActiveSheetId = previousSheetId
    worksheet = sheet
    lastBridgeRows = []
    lastColumnKeys = model.columns.map((column) => String(column.key || ''))
    locked = false
    lastModelPayload = cloneJson(model)
    document.body.classList.remove('kargo-locked')
    const activePayload = buildBridgePayload()
    if (activePayload) {
      activePayload.activeSheetChanged = true
      const json = JSON.stringify(activePayload)
      safeCall('sheetSnapshotChanged', json)
      safeCall('snapshotAvailable', json)
      refreshPageBreakPlan(activePayload.workbook)
    }
    return String(sheet.getSheetId?.() || '')
  } catch (error) {
    suppressSheetCreatedEvent = false
    locked = previousLock
    document.body.classList.toggle('kargo-locked', locked)
    console.error('[Kargo] Add invoice sheet failed', error)
    safeCall('webError', `Gagal menambah sheet invoice: ${error?.message || error}`)
    return null
  }
}

function uniqueInvoiceSheetName(sourceName) {
  const base = `Copy of ${String(sourceName || 'Invoice').trim() || 'Invoice'}`
  const used = new Set((workbook?.getSheets?.() || []).map((sheet) =>
    String(sheet.getSheetName?.() || '').trim().toLocaleLowerCase()
  ))
  let candidate = base.slice(0, 31)
  if (!used.has(candidate.toLocaleLowerCase())) return candidate
  for (let index = 2; index < 10000; index += 1) {
    const suffix = ` (${index})`
    candidate = `${base.slice(0, Math.max(1, 31 - suffix.length))}${suffix}`
    if (!used.has(candidate.toLocaleLowerCase())) return candidate
  }
  return `Copy ${Date.now()}`.slice(0, 31)
}

function moveInvoiceSheetToFront(sheetId) {
  try {
    const targetId = String(sheetId || worksheet?.getSheetId?.() || '')
    const apiWorkbook = univerAPI?.getActiveWorkbook?.() || workbook
    const target = apiWorkbook?.getSheetBySheetId?.(targetId)
    if (!apiWorkbook || !target) return false

    const sheets = apiWorkbook.getSheets?.() || []
    if (sheets.length && String(sheets[0]?.getSheetId?.() || '') === targetId) return true

    apiWorkbook.moveSheet(target, 0)
    const reorderedSheets = apiWorkbook.getSheets?.() || []
    if (String(reorderedSheets[0]?.getSheetId?.() || '') !== targetId) return false

    // Unlike cell edits, reordering must remain saveable while the selected
    // invoice is LUNAS/BATAL. Python marks the workbook dirty without touching
    // the locked invoice payload; the normal Save flow captures the new order.
    safeCall('workbookOrderChanged')
    return true
  } catch (error) {
    console.error('[Kargo] Move invoice sheet to front failed', error)
    safeCall('webError', `Could not move the sheet to the first position: ${error?.message || error}`)
    return false
  }
}

function copyInvoiceSheetToFront(sheetId) {
  try {
    const targetId = String(sheetId || worksheet?.getSheetId?.() || '')
    const apiWorkbook = univerAPI?.getActiveWorkbook?.() || workbook
    const source = apiWorkbook?.getSheetBySheetId?.(targetId)
    if (!apiWorkbook || !source) return false

    // Reuse Kargo's existing native '+' draft initialization, but source only
    // the invoice columns and safe defaults. Transaction rows are never copied.
    const sourcePayload = buildBridgePayloadForSheet(source)
    const columns = Array.isArray(sourcePayload?.columns) && sourcePayload.columns.length
      ? cloneJson(sourcePayload.columns)
      : cloneJson(lastModelPayload?.columns || [])
    if (!columns.length) {
      safeCall('webError', 'The source sheet does not contain an Invoice column layout to copy.')
      return false
    }

    const sourceName = String(source.getSheetName?.() || 'Invoice')
    const newName = uniqueInvoiceSheetName(sourceName)
    const sourceMeta = sourcePayload?.sheetMeta || sheetMetaFor(source)
    const draftMeta = createDraftInvoiceSheetMeta(sourceMeta, newName)
    const createdSheetId = addInvoiceSheet({
      sheetName: newName,
      index: 0,
      columns,
      sheetMeta: draftMeta,
    })
    return Boolean(createdSheetId)
  } catch (error) {
    console.error('[Kargo] Copy invoice sheet to front failed', error)
    safeCall('webError', `Could not create a blank draft copy: ${error?.message || error}`)
    return false
  }
}

function setInvoiceSheetMeta(sheetId, meta) {
  if (!workbook) return false
  const sheet = sheetId ? workbook.getSheetBySheetId(String(sheetId)) : worksheet
  if (!sheet) return false
  setSheetMetaFor(sheet, meta)
  return true
}

function renameInvoiceSheet(sheetId, sheetName, metadata = {}) {
  if (!workbook) return false
  const id = String(sheetId || '').trim()
  const name = String(sheetName || '').trim()
  if (!id || !name) return false
  const target = workbook.getSheetBySheetId(id)
  if (!target || typeof target.setName !== 'function') return false

  // Avoid an ambiguous Univer rename when a user-created sheet already uses
  // the exact invoice number. The invoice remains saved; caller can report this.
  const conflict = (workbook.getSheets?.() || []).some((item) =>
    String(item.getSheetId?.() || '') !== id
      && String(item.getSheetName?.() || '').trim().toUpperCase() === name.toUpperCase()
  )
  if (conflict) {
    console.warn('[Kargo] Invoice sheet name is already used by another sheet:', name)
    return false
  }

  const previousProgrammaticChange = programmaticChange
  const previousLocked = locked
  programmaticChange = true
  // The target is a newly persisted DRAFT sheet. Temporarily bypass a lock
  // inherited from another active LUNAS/BATAL sheet for this one system rename.
  locked = false
  document.body.classList.remove('kargo-locked')
  pendingSystemSheetRenames.set(id, name)
  try {
    const currentName = String(target.getSheetName?.() || '')
    if (currentName === name) pendingSystemSheetRenames.delete(id)
    else target.setName(name)
    const actualName = String(target.getSheetName?.() || '')
    if (actualName !== name) {
      pendingSystemSheetRenames.delete(id)
      console.warn('[Kargo] Univer rejected the invoice sheet name:', name, actualName)
      return false
    }
    const currentMeta = sheetMetaFor(target)
    const savedMeta = {
      ...currentMeta,
      ...(metadata && typeof metadata === 'object' ? cloneJson(metadata) : {}),
      sheet_name: name,
    }
    // A successful database rename marks this sheet as persisted, not a draft.
    delete savedMeta.is_new_sheet
    setSheetMetaFor(target, savedMeta)
    return true
  } catch (error) {
    pendingSystemSheetRenames.delete(id)
    console.warn('[Kargo] Invoice sheet rename failed:', name, error)
    return false
  } finally {
    programmaticChange = previousProgrammaticChange
    locked = previousLocked
    document.body.classList.toggle('kargo-locked', locked)
  }
}

function renameInvoiceSheets(entries) {
  if (!Array.isArray(entries)) return JSON.stringify([])
  const results = entries.map((entry) => {
    const sheetId = String(entry?.sheetId || '').trim()
    const sheetName = String(entry?.sheetName || '').trim()
    const metadata = entry?.metadata && typeof entry.metadata === 'object' ? entry.metadata : {}
    let renamed = false
    try {
      renamed = renameInvoiceSheet(sheetId, sheetName, metadata)
    } catch (error) {
      console.warn('[Kargo] Batch invoice sheet rename failed:', sheetId, error)
    }
    return { sheetId, sheetName, renamed }
  })
  return JSON.stringify(results)
}

function activateInvoiceSheet(sheetId) {
  if (!workbook || !sheetId) return false
  const sheet = workbook.getSheetBySheetId(String(sheetId))
  if (!sheet) return false
  workbook.setActiveSheet(sheet)
  return true
}

function setModelCell(row, key, value, formula, sheetId = '') {
  if (!worksheet) return
  // Sama seperti syncWorkbookFromModel: abaikan edit sel basi dari
  // sheet yang sudah tidak aktif.
  const targetSheetId = String(sheetId || '')
  const activeSheetId = String(worksheet.getSheetId?.() || '')
  if (targetSheetId && activeSheetId && targetSheetId !== activeSheetId) return
  const columnIndex = lastColumnKeys.indexOf(String(key))
  if (columnIndex < 0) return
  const previousProgrammaticState = programmaticChange
  programmaticChange = true
  try {
    const columnMeta = worksheet.getColumnCustomMetadata(columnIndex) || {}
    setCellValue(worksheet, Number(row) + 1, columnIndex, value, columnMeta.kargoType || 'text', formula)
    applyMeasurementColumnVisibility(worksheet)
    const snapshotPayload = buildBridgePayload()
    if (snapshotPayload) {
      safeCall('snapshotAvailable', JSON.stringify(snapshotPayload))
      refreshPageBreakPlan(snapshotPayload.workbook)
    }
  } finally {
    programmaticChange = previousProgrammaticState
  }
}

function setModelSelection(row, key) {
  if (!worksheet) return
  const columnIndex = lastColumnKeys.indexOf(String(key))
  if (columnIndex < 0) return
  try {
    worksheet.getRange(`${columnName(columnIndex)}${Number(row) + 2}`).activate()
  } catch (error) {
    console.debug('[Kargo] Could not move active selection', error)
  }
}

function applyTheme(theme) {
  if (!theme || typeof theme !== 'object') return
  document.documentElement.style.setProperty('--kargo-font-family', theme.fontFamily || 'Roboto')
  document.documentElement.style.setProperty('--kargo-font-size', `${Number(theme.fontSize || 9.5) * 1.333}px`)
  document.documentElement.style.setProperty('--kargo-bg', theme.bg || '#ffffff')
  document.documentElement.style.setProperty('--kargo-text', theme.text || '#202124')
  document.documentElement.style.setProperty('--kargo-border', theme.border || '#d8dde5')
  document.body.classList.toggle('kargo-dark', Boolean(theme.dark))
  try { univerAPI?.toggleDarkMode?.(Boolean(theme.dark)) } catch (error) {
    console.debug('[Kargo] Could not switch Univer dark mode', error)
  }
}

function getKargoNativeRibbonTabList() {
  const root = document.getElementById('univer-app')
  if (!root) return null

  // Kargo configures ribbonType: 'classic'. In Univer 1.6.1 that menu is
  // rendered by ClassicMenu, which has role="tablist" but deliberately does
  // NOT carry the data-u-comp="ribbon-grid-menu" marker (that marker belongs
  // to RibbonGridMenu / ribbonType: 'grid'). Identify the actual main tab row
  // by its native labels instead of relying on the grid-only marker.
  const candidates = [...root.querySelectorAll('[role="tablist"]')]
  return candidates.find((list) => {
    const labels = [...list.querySelectorAll('button[role="tab"]')]
      .map((tab) => (tab.textContent || '').normalize('NFKC').trim().toLowerCase())
    // Label ribbon mengikuti locale id-ID (Mulai/Sisipkan/Tampilan);
    // label en-US tetap diterima agar deteksi tidak rapuh bila locale berubah.
    const has = (...names) => names.some((name) => labels.includes(name))
    return has('tampilan', 'view') && has('mulai', 'start') && has('sisipkan', 'insert')
  }) || null
}

function ensureKargoRibbonTooltipSuppression(tabList) {
  if (!tabList) return

  // Hide only tooltip popups triggered by the top-level ribbon tabs. Tooltips
  // for buttons, selectors, cells and context menus remain native Univer UI.
  if (!document.getElementById('kargo-main-ribbon-tooltip-style')) {
    const style = document.createElement('style')
    style.id = 'kargo-main-ribbon-tooltip-style'
    style.textContent = `
      html.kargo-main-ribbon-tooltip-off [role="tooltip"],
      html.kargo-main-ribbon-tooltip-off .univer-tooltip {
        display: none !important;
        visibility: hidden !important;
        opacity: 0 !important;
        pointer-events: none !important;
      }
    `
    document.head.appendChild(style)
  }

  const triggerSelector = 'button[role="tab"], button[data-kargo-page-setup="true"]'
  for (const button of tabList.querySelectorAll(triggerSelector)) {
    // Remove browser-native title tooltips if a Univer version adds them.
    button.removeAttribute('title')
    button.removeAttribute('data-tooltip')
  }

  if (tabList.dataset.kargoTooltipSuppressionReady === 'true') return
  tabList.dataset.kargoTooltipSuppressionReady = 'true'

  const isRibbonTabTarget = (target) => {
    if (!(target instanceof Element)) return false
    return Boolean(target.closest(triggerSelector))
  }
  const hideTooltip = () => document.documentElement.classList.add('kargo-main-ribbon-tooltip-off')
  const showTooltip = () => document.documentElement.classList.remove('kargo-main-ribbon-tooltip-off')

  tabList.addEventListener('pointerover', (event) => {
    if (isRibbonTabTarget(event.target)) hideTooltip()
  }, true)
  tabList.addEventListener('pointerleave', showTooltip)
  tabList.addEventListener('focusin', (event) => {
    if (isRibbonTabTarget(event.target)) hideTooltip()
  }, true)
  tabList.addEventListener('focusout', (event) => {
    if (!isRibbonTabTarget(event.relatedTarget)) showTooltip()
  }, true)
}

function ensureKargoPageSetupRibbonButton() {
  const root = document.getElementById('univer-app')
  if (!root) return false

  // The current app uses Univer's ClassicMenu. Keep all native tabs intact and
  // add one normal button immediately after View.
  const tabList = getKargoNativeRibbonTabList()
  if (!tabList) return false

  ensureKargoRibbonTooltipSuppression(tabList)

  const current = tabList.querySelector('[data-kargo-page-setup="true"]')
  if (current) {
    current.removeAttribute('title')
    ensureKargoRibbonTooltipSuppression(tabList)
    return true
  }

  const nativeTabs = [...tabList.querySelectorAll('button[role="tab"]')]
  if (!nativeTabs.length) return false

  const referenceTab = nativeTabs.find((tab) =>
    ['tampilan', 'view'].includes((tab.textContent || '').normalize('NFKC').trim().toLowerCase())
  )
  if (!referenceTab) return false

  const button = document.createElement('button')
  button.type = 'button'
  button.dataset.kargoPageSetup = 'true'
  button.textContent = 'Pengaturan Halaman'
  button.setAttribute('aria-label', 'Pengaturan Halaman Invoice')
  button.setAttribute('aria-haspopup', 'dialog')
  button.tabIndex = 0

  // Reuse the native ClassicMenu tab styling, but force the non-selected state
  // even if View happens to be the active tab when the button is inserted.
  button.className = referenceTab.className
  button.classList.remove(
    'univer-bg-primary-50',
    'univer-font-semibold',
    'univer-text-primary-600',
    'univer-shadow-sm',
    'dark:!univer-bg-primary-900',
    'dark:!univer-text-primary-300',
    'univer-border-primary-600',
    'univer-text-primary-700',
  )
  button.classList.add(
    'univer-bg-transparent',
    'univer-text-gray-700',
    'dark:!univer-text-gray-200',
  )
  button.style.marginLeft = '3px'
  button.style.flex = '0 0 auto'
  button.addEventListener('click', (event) => {
    event.preventDefault()
    event.stopPropagation()
    if (!safeCall('openPageSetup')) {
      console.error('[Kargo] Page Setup dialog could not be opened: Qt bridge is unavailable.')
    }
  })

  referenceTab.insertAdjacentElement('afterend', button)
  ensureKargoRibbonTooltipSuppression(tabList)
  return true
}

function initializeKargoPageSetupRibbonButton() {
  const root = document.getElementById('univer-app')
  if (!root) return

  if (!kargoPageSetupMenuObserver) {
    kargoPageSetupMenuObserver = new MutationObserver(() => {
      ensureKargoPageSetupRibbonButton()
    })
    kargoPageSetupMenuObserver.observe(root, { childList: true, subtree: true })
  }
  // First attempt covers a ribbon which already exists; the observer handles
  // React mount/re-render and contextual ribbon updates afterwards.
  ensureKargoPageSetupRibbonButton()
}

function initializeBridge() {
  if (typeof QWebChannel === 'undefined' || !window.qt?.webChannelTransport) {
    safeCall('webError', 'QWebChannel tidak tersedia pada Qt WebEngine.')
    return
  }
  new QWebChannel(window.qt.webChannelTransport, (channel) => {
    bridge = channel.objects.kargoBridge
    safeCall('webReady')
  })
}

window.kargoLoadModel = (payload) => {
  if (!univerAPI) return
  createWorkbookFromModel(payload || {})
}
window.kargoSyncModel = (payload) => syncWorkbookFromModel(payload || {})
window.kargoCaptureCurrentModel = () => {
  if (!worksheet || programmaticChange) return null
  try {
    const payload = buildBridgePayload()
    if (!payload) return null
    // The Python model is about to receive this exact snapshot. Cancel the
    // pending debounced duplicate so it cannot race with the template rebuild.
    if (snapshotTimer) {
      window.clearTimeout(snapshotTimer)
      snapshotTimer = null
    }
    return JSON.stringify(payload)
  } catch (error) {
    console.error('[Kargo] Unable to capture current model before template switch', error)
    return null
  }
}
window.kargoRestoreSnapshot = (snapshot, sheetsMetadata = []) => restoreWorkbook(snapshot, sheetsMetadata)
window.kargoSetPageSetup = (pageSetup = {}, invoiceData = null) => {
  currentPageSetup = { ...(currentPageSetup || {}), ...(pageSetup || {}) }
  if (invoiceData && typeof invoiceData === 'object') currentInvoicePdfData = { ...invoiceData }
  refreshPageBreakPlan()
}
// Python checks this marker before dispatching a request. It prevents an old
// vendor bundle from accepting a call but never returning a correlated result.
function withTimeout(promise, timeoutMs, message) {
  let timer = null
  return new Promise((resolve, reject) => {
    timer = window.setTimeout(() => reject(new Error(message)), timeoutMs)
    Promise.resolve(promise).then(
      (value) => { if (timer !== null) window.clearTimeout(timer); resolve(value) },
      (error) => { if (timer !== null) window.clearTimeout(timer); reject(error) },
    )
  })
}

window.kargoPdfRequestProtocol = 1
window.kargoPdfBridgeDiagnostics = () => ({
  bridgeReady: Boolean(bridge),
  pdfProgressAvailable: typeof bridge?.pdfProgress === 'function',
  pdfReadyAvailable: typeof bridge?.pdfReady === 'function',
  pdfErrorAvailable: typeof bridge?.pdfError === 'function',
  workbookReady: Boolean(workbook && worksheet),
})
window.kargoGeneratePdf = async (pageSetup = {}, invoiceData = null, requestId = '') => {
  const pdfRequestId = String(requestId || '')
  const sendPdfEvent = (method, data) => {
    const envelope = JSON.stringify({ request_id: pdfRequestId, ...data })
    if (!safeCall(method, envelope)) {
      console.error(`[Kargo] Could not deliver ${method} through Qt WebChannel`, pdfRequestId)
      return false
    }
    return true
  }
  try {
    currentPageSetup = { ...(currentPageSetup || {}), ...(pageSetup || {}) }
    if (invoiceData && typeof invoiceData === 'object') currentInvoicePdfData = { ...invoiceData }
    if (!workbook || !worksheet) throw new Error('Workbook Univer belum siap.')
    sendPdfEvent('pdfProgress', { stage: 'snapshot', message: 'Membaca data worksheet Univer...' })

    // Page Setup changes do not trigger formula calculation. Calling
    // onCalculationResultApplied() here would wait for a future formula event
    // and could leave the Live Preview stuck forever. Read the current workbook
    // snapshot directly; formula cells are refreshed from worksheet.getValue()
    // immediately below before they are passed to pdfmake.

    const snapshot = currentSnapshot()
    if (!snapshot) throw new Error('Gagal mengambil snapshot workbook Univer.')
    // Normalize zero placeholders and apply measurement visibility to the PDF
    // snapshot only. Printing/preview must never issue hide/show commands to
    // the live Univer sheet, because those commands can generate dirty events.
    normalizeMeasurementZeroPlaceholders(snapshot)
    snapshot.custom = {
      ...(snapshot.custom || {}),
      kargoActiveSheetId: worksheet.getSheetId(),
    }
    applyMeasurementColumnVisibilityToSnapshot(snapshot, worksheet.getSheetId())
    sendPdfEvent('pdfProgress', { stage: 'layout', message: 'Menghitung layout halaman...' })
    refreshPageBreakPlan(snapshot)
    // Some formula cells store the source expression separately from the
    // displayed result. Resolve their current calculated values before handing
    // the snapshot to pdfmake, so printed values match the visible worksheet.
    const activeSheetId = snapshot.custom?.kargoActiveSheetId || snapshot.sheetOrder?.[0]
    const activeSheet = activeSheetId ? snapshot.sheets?.[activeSheetId] : null
    for (const [rowKey, rowCells] of Object.entries(activeSheet?.cellData || {})) {
      const rowIndex = Number(rowKey)
      if (!Number.isInteger(rowIndex) || rowIndex < 0) continue
      for (const [columnKey, cell] of Object.entries(rowCells || {})) {
        if (!cell || !String(cell.f || '').trim()) continue
        const columnIndex = Number(columnKey)
        if (!Number.isInteger(columnIndex) || columnIndex < 0) continue
        try {
          cell.v = worksheet.getRange(`${columnName(columnIndex)}${rowIndex + 1}`).getValue() ?? ''
        } catch (_) { /* Preserve the cached value if formula lookup fails. */ }
      }
    }
    // Formula cells can resolve to numeric zero even though the user-facing
    // measurement is effectively empty. Blank those values on the PDF copy,
    // never on the live workbook, after formula values have been refreshed.
    normalizeMeasurementZeroPlaceholders(snapshot, true)

    sendPdfEvent('pdfProgress', {
      stage: 'load_pdfmake',
      message: 'Menyiapkan modul ekspor PDF (hanya dimuat saat diperlukan)...',
    })
    const pdfExporter = await withTimeout(
      loadInvoicePdfExporter(),
      60000,
      'Modul ekspor PDFMake tidak selesai dimuat dalam 60 detik.'
    )
    sendPdfEvent('pdfProgress', { stage: 'render', message: 'pdfmake sedang merender halaman PDF...' })
    const blob = await withTimeout(
      pdfExporter.buildInvoicePdfBlob(snapshot, pageSetup || {}, invoiceData || null),
      45000,
      'pdfmake tidak menyelesaikan rendering dalam 45 detik.'
    )
    sendPdfEvent('pdfProgress', { stage: 'encode', message: 'PDF selesai dirender; menyiapkan data untuk Preview...' })
    const bytes = new Uint8Array(await withTimeout(
      blob.arrayBuffer(),
      15000,
      'PDF selesai dirender tetapi proses konversi datanya melewati 15 detik.'
    ))
    let binary = ''
    const chunkSize = 0x8000
    for (let offset = 0; offset < bytes.length; offset += chunkSize) {
      binary += String.fromCharCode(...bytes.subarray(offset, offset + chunkSize))
    }
    sendPdfEvent('pdfReady', { payload: btoa(binary) })
  } catch (error) {
    console.error('[Kargo] PDFMake export failed', error)
    sendPdfEvent('pdfError', { message: String(error?.message || error) })
  }
}
window.kargoCaptureWorkbook = () => captureWorkbookPayload()
window.kargoAddInvoiceSheet = (payload) => addInvoiceSheet(payload)
window.kargoSetInvoiceSheetMeta = (sheetId, meta) => setInvoiceSheetMeta(sheetId, meta)
window.kargoRenameInvoiceSheet = (sheetId, sheetName, meta) => renameInvoiceSheet(sheetId, sheetName, meta)
window.kargoRenameInvoiceSheets = (entries) => renameInvoiceSheets(entries)
window.kargoActivateInvoiceSheet = (sheetId) => activateInvoiceSheet(sheetId)
window.kargoSyncActiveSheetModel = (payload) => syncWorkbookFromModel(payload)
window.kargoSetModelCell = (row, key, value, formula = '', sheetId = '') => setModelCell(row, key, value, formula, sheetId)
window.kargoSetModelSelection = (row, key) => setModelSelection(row, key)
window.kargoSetLocked = (value) => {
  locked = Boolean(value)
  document.body.classList.toggle('kargo-locked', locked)
}
window.kargoApplyTheme = (theme) => applyTheme(theme)
window.kargoSetColumnWidth = (column, width) => {
  try { worksheet?.setColumnWidth(Number(column), Number(width)) } catch (_) { /* Ignore. */ }
}
window.kargoAdjustZoom = (direction) => {
  try {
    const activeSheet = univerAPI?.getActiveWorkbook?.()?.getActiveSheet?.() || worksheet
    if (!activeSheet) return null
    const current = Number(activeSheet.getZoom?.() || 1)
    const step = Number(direction) > 0 ? 0.1 : -0.1
    const next = Math.max(0.1, Math.min(4, Math.round((current + step) * 100) / 100))
    activeSheet.zoom(next)
    return next
  } catch (error) {
    console.warn('[Kargo] Ctrl+Scroll zoom failed', error)
    return null
  }
}

window.kargoDebugPageBreaks = () => ({
  overlayConnected: Boolean(pageBreakOverlay?.isConnected),
  overlayParent: pageBreakOverlay?.parentElement?.id || null,
  mainCanvasFound: Boolean(getPageBreakCanvas()),
  hasWorksheet: Boolean(worksheet),
  hasPlan: Boolean(pageBreakPlan),
  showPageBreaks: currentPageSetup?.show_page_breaks !== false,
  pageSetupMenuTabListFound: Boolean(getKargoNativeRibbonTabList()),
  pageSetupMenuButtonFound: Boolean(document.querySelector('[data-kargo-page-setup="true"]')) ,
  rowBreaks: pageBreakPlan?.rowBreaks || [],
  columnBreaks: pageBreakPlan?.columnBreaks || [],
})

const KARGO_MOVE_SHEET_TO_FRONT = 'kargo.sheet.operation.move-to-front'
const KARGO_COPY_SHEET_TO_FRONT = 'kargo.sheet.operation.copy-to-front'
const KARGO_CANCEL_INVOICE = 'kargo.sheet.operation.cancel-invoice'
const UNIVER_REMOVE_SHEET_CONFIRM = 'sheet.command.remove-sheet-confirm'

// Klik kanan tab sheet mengaktifkan sheet itu lebih dulu (perilaku bawaan
// Univer), jadi metadata sheet aktif adalah sheet yang menunya dibuka.
function activeSheetInvoiceMeta() {
  return sheetMetaFor(worksheet) || {}
}

function activeSheetIsSavedInvoice() {
  return Boolean(String(activeSheetInvoiceMeta().no_invoice || '').trim())
}

// Menu konteks tab sheet tidak tahu status bisnis sheet; disabled$ ini
// dievaluasi ulang setiap menu dibuka dan setiap perintah sheet berjalan,
// sehingga Delete membeku untuk sheet Invoice tersimpan tetapi tetap aktif
// untuk sheet draft yang belum tersimpan.
function sheetMenuDisabled$(accessor, evaluate) {
  const commandService = accessor.get(ICommandService)
  return new Observable((subscriber) => {
    const update = () => {
      try {
        subscriber.next(Boolean(evaluate()))
      } catch (error) {
        subscriber.next(false)
      }
    }
    const disposable = commandService.onCommandExecuted((command) => {
      const id = String(command?.id || '')
      if (
        id.includes('sheet.command')
        || id.includes('sheet.operation')
        || id === KARGO_CANCEL_INVOICE
      ) update()
    })
    update()
    return () => disposable.dispose()
  })
}

class KargoInvoiceSheetMenuPlugin extends Plugin {
  constructor(injector) {
    super()
    this._injector = injector
  }

  onStarting() {
    const commandService = this._injector.get(ICommandService)
    const menuManager = this._injector.get(IMenuManagerService)

    this.disposeWithMe(commandService.registerCommand({
      id: KARGO_MOVE_SHEET_TO_FRONT,
      type: CommandType.OPERATION,
      handler: (_accessor, params) => moveInvoiceSheetToFront(params?.subUnitId),
    }))
    this.disposeWithMe(commandService.registerCommand({
      id: KARGO_COPY_SHEET_TO_FRONT,
      type: CommandType.OPERATION,
      handler: (_accessor, params) => copyInvoiceSheetToFront(params?.subUnitId),
    }))
    this.disposeWithMe(commandService.registerCommand({
      id: KARGO_CANCEL_INVOICE,
      type: CommandType.OPERATION,
      handler: (_accessor, params) => {
        // Pembatalan adalah aksi bisnis Python (dialog alasan wajib +
        // transaksi database); JS hanya meneruskan sheet yang diklik kanan.
        safeCall(
          'cancelInvoiceRequested',
          String(params?.subUnitId || worksheet?.getSheetId?.() || ''),
        )
        return true
      },
    }))

    menuManager.mergeMenu({
      [ContextMenuPosition.FOOTER_TABS]: {
        [ContextMenuGroup.OTHERS]: {
          // Sheet Invoice yang sudah tersimpan tidak boleh dihapus dari
          // Workbook; bekukan menu Delete-nya. Sheet draft yang belum
          // tersimpan tetap dapat dihapus. Proteksi BeforeSheetDelete
          // tetap menjadi pengaman terakhir di belakang menu ini.
          [UNIVER_REMOVE_SHEET_CONFIRM]: {
            order: 0,
            menuItemFactory: (accessor) => ({
              id: UNIVER_REMOVE_SHEET_CONFIRM,
              type: MenuItemType.BUTTON,
              title: 'sheets-ui.sheetConfig.delete',
              disabled$: sheetMenuDisabled$(accessor, () => (
                activeSheetIsSavedInvoice()
                || (workbook?.getSheets?.() || []).length <= 1
              )),
            }),
          },
          // The native copy command clones all values and Kargo billing metadata.
          // Hide it here so users use the safe blank-DRAFT copy action instead.
          'sheet.command.copy-sheet': { hidden: true },
          [KARGO_MOVE_SHEET_TO_FRONT]: {
            order: 11,
            menuItemFactory: () => ({
              id: KARGO_MOVE_SHEET_TO_FRONT,
              type: MenuItemType.BUTTON,
              title: 'Pindah ke Paling Awal',
            }),
          },
          [KARGO_COPY_SHEET_TO_FRONT]: {
            order: 12,
            menuItemFactory: () => ({
              id: KARGO_COPY_SHEET_TO_FRONT,
              type: MenuItemType.BUTTON,
              title: 'Salin ke Paling Awal (Draft Kosong)',
            }),
          },
          [KARGO_CANCEL_INVOICE]: {
            order: 13,
            menuItemFactory: (accessor) => ({
              id: KARGO_CANCEL_INVOICE,
              type: MenuItemType.BUTTON,
              title: 'Batalkan Invoice…',
              // Draft belum bernomor dan sheet terminal tidak dapat
              // dibatalkan; alasan lain (pembayaran, workbook dirty)
              // dijelaskan Python saat item diklik.
              disabled$: sheetMenuDisabled$(accessor, () => {
                const meta = activeSheetInvoiceMeta()
                const status = String(meta.status || '').trim().toUpperCase()
                return !String(meta.no_invoice || '').trim()
                  || status === 'LUNAS'
                  || status === 'BATAL'
              }),
            }),
          },
        },
      },
    })
  }
}

Inject(Injector)(KargoInvoiceSheetMenuPlugin, undefined, 0)
KargoInvoiceSheetMenuPlugin.pluginName = 'KARGO_INVOICE_SHEET_MENU_PLUGIN'
KargoInvoiceSheetMenuPlugin.packageName = '@kargo/invoice-univer'
KargoInvoiceSheetMenuPlugin.version = APP_VERSION
KargoInvoiceSheetMenuPlugin.type = UniverInstanceType.UNIVER_SHEET

function initializeUniver() {
  try {
    initializePageBreakOverlay()
    const result = createUniver({
      locale: LocaleType.ID_ID,
      locales: {
        [LocaleType.ID_ID]: mergeLocales(
          UniverPresetSheetsCoreIdID,
          UniverPresetSheetsFilterIdID,
          UniverPresetSheetsSortIdID,
          UniverPresetSheetsDataValidationIdID,
          UniverPresetSheetsConditionalFormattingIdID,
          UniverPresetSheetsFindReplaceIdID,
          UniverPresetSheetsHyperLinkIdID,
          UniverPresetSheetsTableIdID,
          UniverPresetSheetsDrawingIdID,
          UniverPresetSheetsNoteIdID,
          UniverPresetSheetsThreadCommentIdID,
        ),
      },
      plugins: [KargoInvoiceSheetMenuPlugin],
      presets: [
        UniverSheetsCorePreset({
        // Keep the original Univer desktop spreadsheet interface. The Kargo
        // layer only supplies invoice data and application-specific actions.
        container: 'univer-app',
        header: true,
        toolbar: true,
        ribbonType: 'classic',
        contextMenu: true,
        formulaBar: true,
        footer: {
          sheetBar: true,
          statisticBar: true,
          menus: true,
          zoomSlider: true,
          addSheetButtonConfig: {
            show: true,
            defaultRowCount: MIN_SHEET_ROWS,
            defaultColumnCount: MIN_SHEET_COLUMNS,
          },
        },
        sheets: {
          // Native Excel-like fill handle and overwrite warning.
          enableFillHandle: true,
          warnBeforeDragOverwrite: true,
          selectionAnimation: true,
          // Merged text can grow its row; arrow keys do not wrap at sheet edge.
          autoHeightForMergedCells: true,
          allowArrowKeyWrapOnSheetBoundary: false,
        },
        }),
        // Data handling: AutoFilter, single/multi-column sorting, validation,
        // conditional formatting, Find & Replace, hyperlinks and Tables.
        UniverSheetsFilterPreset(),
        UniverSheetsSortPreset(),
        UniverSheetsDataValidationPreset({
          showEditOnDropdown: true,
          showSearchOnDropdown: true,
        }),
        UniverSheetsConditionalFormattingPreset(),
        UniverSheetsFindReplacePreset(),
        UniverSheetsHyperLinkPreset(),
        UniverSheetsTablePreset(),
        // Cell notes, threaded comments and floating/in-cell images.
        UniverSheetsDrawingPreset({ allowImageSize: 5 * 1024 * 1024 }),
        UniverSheetsNotePreset(),
        UniverSheetsThreadCommentPreset(),
      ],
    })
    univer = result.univer
    univerAPI = result.univerAPI
    initializeBridge()
    initializeKargoPageSetupRibbonButton()
  } catch (error) {
    console.error('[Kargo] Univer initialization failed', error)
    safeCall('webError', `Univer gagal diinisialisasi: ${error?.stack || error}`)
  }
}

initializeUniver()