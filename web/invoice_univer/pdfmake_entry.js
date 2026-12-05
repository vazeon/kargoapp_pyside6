// Loaded on demand only when Kargo generates an Invoice PDF.
import { buildInvoicePdfBlob } from './pdfmake_export.js'

window.KargoInvoicePdf = Object.freeze({ buildInvoicePdfBlob })
