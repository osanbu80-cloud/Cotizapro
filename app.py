import json
import os
import re
import sqlite3
import uuid
from datetime import datetime, timedelta
from functools import wraps
from pathlib import Path

from flask import (
    Flask, flash, g, jsonify, redirect, render_template_string,
    request, send_file, session, url_for
)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "cotiza_pro.db"
RECEIPTS_DIR = BASE_DIR / "pro_receipts"
PDFS_DIR = BASE_DIR / "pdfs"
RECEIPTS_DIR.mkdir(exist_ok=True)
PDFS_DIR.mkdir(exist_ok=True)

NEQUI_PRO = "3043711233"
FREE_QUOTE_LIMIT = 10
PRO_PRICE_COP = 14900

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "cotiza-pro-local-dev-key-2026")
app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024


def get_db():
    if "db" not in g:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        g.db = conn
    return g.db


@app.teardown_appcontext
def close_db(exc=None):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            identifier TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            pro_expires_at TEXT,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS workspaces (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER UNIQUE NOT NULL,
            business_name TEXT NOT NULL DEFAULT 'Mi Negocio',
            phone TEXT NOT NULL DEFAULT '',
            city TEXT NOT NULL DEFAULT 'Cali',
            payment_accounts TEXT NOT NULL DEFAULT '',
            warranty_note TEXT NOT NULL DEFAULT 'Garantia de 180 dias sobre mano de obra.',
            default_currency TEXT NOT NULL DEFAULT 'COP',
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS quotes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            code TEXT UNIQUE NOT NULL,
            client_name TEXT NOT NULL,
            client_phone TEXT NOT NULL DEFAULT '',
            job_title TEXT NOT NULL,
            items_json TEXT NOT NULL,
            total_amount INTEGER NOT NULL DEFAULT 0,
            advance_amount INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'Pendiente',
            currency TEXT NOT NULL DEFAULT 'COP',
            created_at TEXT NOT NULL,
            paid_at TEXT,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS pro_receipts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            filename TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );
    """)
    conn.commit()
    conn.close()


def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("user_id"):
            return redirect(url_for("auth"))
        user = get_db().execute("SELECT * FROM users WHERE id = ?", (session["user_id"],)).fetchone()
        if not user:
            session.clear()
            return redirect(url_for("auth"))
        g.user = user
        ws = get_db().execute("SELECT * FROM workspaces WHERE user_id = ?", (user["id"],)).fetchone()
        if not ws:
            get_db().execute(
                "INSERT INTO workspaces (user_id, business_name, city, warranty_note, default_currency) VALUES (?, ?, ?, ?, ?)",
                (user["id"], "cotiza-pro-local", "Cali", "Garantia de 180 dias sobre mano de obra.", "COP"),
            )
            get_db().commit()
            ws = get_db().execute("SELECT * FROM workspaces WHERE user_id = ?", (user["id"],)).fetchone()
        g.ws = ws
        return fn(*args, **kwargs)
    return wrapper


def fmt_money(amount, currency="COP"):
    val = int(round(float(amount or 0)))
    formatted = f"{val:,}".replace(",", ".")
    return f"${formatted}" if currency == "COP" else f"US${formatted}"


def is_pro_active(user_row):
    exp = user_row["pro_expires_at"]
    if not exp:
        return False
    try:
        return datetime.fromisoformat(exp) > datetime.now()
    except Exception:
        return False



def get_quote_usage(user_id):
    row = get_db().execute("SELECT COUNT(*) AS cnt FROM quotes WHERE user_id = ?", (user_id,)).fetchone()
    used = int((row["cnt"] if isinstance(row, dict) else row[0]) or 0)
    return used, max(0, FREE_QUOTE_LIMIT - used)

def get_kpis(user_id, currency):
    db = get_db()
    month_prefix = datetime.now().strftime("%Y-%m")
    quotes = db.execute("SELECT * FROM quotes WHERE user_id = ?", (user_id,)).fetchall()

    paid_month = 0
    to_collect = 0
    active_count = 0

    for q in quotes:
        st = q["status"]
        total = int(q["total_amount"] or 0)
        adv = int(q["advance_amount"] or 0)
        if st == "Pagada":
            active_count += 1
            paid_at = (q["paid_at"] or q["created_at"] or "")[:7]
            if paid_at == month_prefix:
                paid_month += total
        elif st == "Pendiente":
            active_count += 1
            to_collect += max(0, total - adv)

    return {
        "paid_month": fmt_money(paid_month, currency),
        "to_collect": fmt_money(to_collect, currency),
        "orders_count": active_count,
    }


def generate_quote_pdf(quote_row, ws_row, user_row):
    pdf_path = PDFS_DIR / f"{quote_row['code']}.pdf"
    items = json.loads(quote_row["items_json"] or "[]")
    curr = quote_row["currency"] or ws_row["default_currency"] or "COP"
    total = int(quote_row["total_amount"] or 0)
    adv = int(quote_row["advance_amount"] or 0)
    balance = max(0, total - adv)

    def clean(txt):
        return str(txt or "").encode("latin-1", "replace").decode("latin-1")

    try:
        from fpdf import FPDF

        pdf = FPDF()
        pdf.set_auto_page_break(auto=True, margin=14)
        pdf.add_page()

        # Cabecera azul con recuadro oscuro para ORD-...
        pdf.set_fill_color(24, 72, 210)
        pdf.rect(0, 12, 210, 42, "F")

        pdf.set_text_color(255, 255, 255)
        pdf.set_font("Helvetica", "B", 15)
        pdf.set_xy(12, 18)
        pdf.cell(118, 7, clean((ws_row["business_name"] or "REPARACIONES PROYEC").upper()))

        pdf.set_fill_color(24, 31, 44)
        pdf.set_draw_color(255, 255, 255)
        pdf.set_line_width(0.4)
        pdf.rect(134, 17, 64, 10, "DF")
        pdf.set_font("Helvetica", "B", 9.5)
        pdf.set_xy(134, 18.5)
        pdf.cell(64, 7, clean(quote_row["code"]), align="C")

        created_str = clean((quote_row["created_at"] or "")[:19].replace("T", " "))
        city_raw = (ws_row["city"] or "Cali, Colombia").strip()
        city_str = clean("Cali, Colombia" if city_raw.lower() == "cali" else city_raw)
        phone_str = clean(ws_row["phone"] or "")

        pdf.set_font("Helvetica", "", 8.8)
        pdf.set_xy(12, 29)
        pdf.cell(186, 5, clean(f"Cotizacion / Orden de Servicio | Fecha: {created_str} | {city_str}"))
        if phone_str:
            pdf.set_xy(12, 35)
            pdf.cell(186, 5, clean(f"Telefono / WhatsApp: {phone_str}"))

        # Bloque: Informacion del cliente y servicio
        y = 63
        pdf.set_draw_color(24, 72, 210)
        pdf.set_line_width(0.6)
        pdf.rect(12, y, 186, 8)
        pdf.set_text_color(24, 72, 210)
        pdf.set_font("Helvetica", "B", 9.2)
        pdf.set_xy(15, y + 1.5)
        pdf.cell(180, 5, "INFORMACION DEL CLIENTE Y SERVICIO")

        y += 8
        info_lines = [
            f"Cliente: {quote_row['client_name']}",
            f"WhatsApp: {quote_row['client_phone'] or '-'}",
            f"Trabajo a realizar: {quote_row['job_title']}",
        ]
        info_h = max(21, len(info_lines) * 6.5 + 4)
        pdf.rect(12, y, 186, info_h)
        pdf.set_text_color(17, 24, 39)
        pdf.set_font("Helvetica", "", 9.8)
        cur_y = y + 3
        for line in info_lines:
            pdf.set_xy(15, cur_y)
            pdf.cell(180, 5.5, clean(line))
            cur_y += 6.2

        # Tabla: Detalle de mano de obra y repuestos
        y = y + info_h + 7
        pdf.set_text_color(24, 72, 210)
        pdf.set_font("Helvetica", "B", 9.2)
        pdf.set_xy(12, y)
        pdf.cell(186, 6, "DETALLE DE MANO DE OBRA Y REPUESTOS")

        y += 7
        pdf.set_fill_color(24, 72, 210)
        pdf.set_text_color(255, 255, 255)
        pdf.set_font("Helvetica", "B", 9.5)
        pdf.set_xy(12, y)
        pdf.cell(104, 8, "  Descripcion", border=1, fill=True)
        pdf.cell(20, 8, "Cant.", border=1, fill=True, align="C")
        pdf.cell(31, 8, "Unitario", border=1, fill=True, align="R")
        pdf.cell(31, 8, "Subtotal", border=1, fill=True, align="R")

        y += 8
        pdf.set_text_color(17, 24, 39)
        pdf.set_font("Helvetica", "", 9.5)
        pdf.set_draw_color(24, 72, 210)
        for it in items or [{"name": quote_row["job_title"], "qty": 1, "price": total}]:
            desc = clean(it.get("name", "Item"))[:48]
            qty = int(it.get("qty", 1) or 1)
            price = int(it.get("price", 0) or 0)
            sub = qty * price
            pdf.set_xy(12, y)
            pdf.cell(104, 8, f"  {desc}", border=1)
            pdf.cell(20, 8, str(qty), border=1, align="C")
            pdf.cell(31, 8, clean(fmt_money(price, curr)), border=1, align="R")
            pdf.cell(31, 8, clean(fmt_money(sub, curr)), border=1, align="R")
            y += 8

        # Totales
        y += 4
        pdf.set_fill_color(24, 72, 210)
        pdf.set_text_color(255, 255, 255)
        pdf.set_font("Helvetica", "B", 9.8)
        pdf.set_xy(12, y)
        pdf.cell(124, 8, "  TOTAL COTIZACION", border=1, fill=True)
        pdf.cell(62, 8, clean(fmt_money(total, curr)), border=1, fill=True, align="R")

        y += 8
        pdf.set_text_color(17, 24, 39)
        pdf.set_font("Helvetica", "", 9.5)
        pdf.set_xy(12, y)
        pdf.cell(124, 8, "  Anticipo / Abono recibido", border=1)
        pdf.set_font("Helvetica", "B", 9.5)
        pdf.cell(62, 8, clean(fmt_money(adv, curr)), border=1, align="R")

        y += 8
        pdf.set_fill_color(232, 240, 254)
        pdf.set_xy(12, y)
        pdf.cell(124, 8.5, "  SALDO PENDIENTE POR PAGAR", border=1, fill=True)
        pdf.cell(62, 8.5, clean(fmt_money(balance, curr)), border=1, fill=True, align="R")

        # Datos para consignar / pago
        y += 14
        pdf.set_fill_color(24, 72, 210)
        pdf.set_text_color(255, 255, 255)
        pdf.set_font("Helvetica", "B", 9.2)
        pdf.set_xy(12, y)
        pdf.cell(186, 8, "  DATOS PARA CONSIGNAR / PAGO", border=1, fill=True)

        y += 8
        accounts_txt = ws_row["payment_accounts"] or NEQUI_PRO
        pay_h = 18
        pdf.set_text_color(17, 24, 39)
        pdf.rect(12, y, 186, pay_h)
        pdf.set_font("Helvetica", "B", 9.5)
        pdf.set_xy(15, y + 2.5)
        pdf.cell(180, 5.5, clean(f"Cuentas / Nequi / Bancolombia: {accounts_txt}"))
        pdf.set_font("Helvetica", "", 9.3)
        pdf.set_xy(15, y + 9.5)
        pdf.cell(180, 5.5, clean(f"Contacto para enviar comprobante: {phone_str or NEQUI_PRO}"))

        # Garantia y condiciones
        y += pay_h + 7
        pdf.set_text_color(17, 24, 39)
        pdf.set_font("Helvetica", "B", 9.2)
        pdf.set_xy(12, y)
        pdf.cell(186, 5.5, "GARANTIA Y CONDICIONES")
        pdf.set_font("Helvetica", "", 9.5)
        pdf.set_xy(12, y + 6.5)
        pdf.multi_cell(186, 5.5, clean(ws_row["warranty_note"] or "Garantia de 180 dias sobre mano de obra."))

        # Firmas
        y = max(y + 26, 218)
        pdf.set_draw_color(100, 116, 139)
        pdf.set_line_width(0.4)
        pdf.line(24, y, 92, y)
        pdf.line(118, y, 186, y)

        pdf.set_text_color(51, 65, 85)
        pdf.set_font("Helvetica", "", 9.2)
        pdf.set_xy(24, y + 2.5)
        pdf.cell(68, 5, "Firma / Aceptacion Cliente", align="C")
        pdf.set_xy(118, y + 2.5)
        pdf.cell(68, 5, clean(ws_row["business_name"] or "Negocio"), align="C")

        pdf.output(str(pdf_path))
    except Exception:
        lines = [
            f"{ws_row['business_name']} - {quote_row['code']}",
            f"Cliente: {quote_row['client_name']} | Trabajo: {quote_row['job_title']}",
            f"Total: {fmt_money(total, curr)} | Anticipo: {fmt_money(adv, curr)} | Saldo: {fmt_money(balance, curr)}",
        ]
        stream = "BT /F1 12 Tf 40 740 Td " + " -18 Td ".join(f"({re.sub(r'[()]', '', l)}) Tj" for l in lines) + " ET"
        content = (
            "%PDF-1.4\n1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
            "2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
            "3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n"
            f"4 0 obj << /Length {len(stream)} >> stream\n{stream}\nendstream endobj\n"
            "5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n"
            "xref\n0 6\n0000000000 65535 f \n"
            "trailer << /Size 6 /Root 1 0 R >>\nstartxref\n0\n%%EOF\n"
        )
        pdf_path.write_text(content, encoding="latin-1", errors="replace")

    return pdf_path
BASE_CSS = """
:root {
  --bg: #eef2f7;
  --card: #ffffff;
  --ink: #111827;
  --muted: #64748b;
  --line: #dbe3ee;
  --primary: #2563eb;
  --primary-dark: #1d4ed8;
  --ok-bg: #dcfce7;
  --ok-ink: #166534;
  --warn-bg: #fef3c7;
  --warn-ink: #92400e;
  --danger-bg: #fee2e2;
  --danger-ink: #991b1b;
  --soft: #f1f5f9;
}
* { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
body {
  margin: 0;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  background: var(--bg);
  color: var(--ink);
  padding-bottom: 84px;
}
.wrap {
  max-width: 540px;
  margin: 0 auto;
  padding: 14px 14px 20px;
}
.kpis {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 10px;
  margin-bottom: 12px;
}
.kpi {
  background: var(--card);
  border-radius: 16px;
  padding: 12px 10px;
  box-shadow: 0 2px 10px rgba(15, 23, 42, 0.05);
}
.kpi-label { font-size: 12px; color: var(--muted); font-weight: 600; margin-bottom: 4px; }
.kpi-val { font-size: 20px; font-weight: 800; line-height: 1.1; }
.kpi-val.green { color: #16a34a; }
.kpi-val.amber { color: #d97706; }
.kpi-val.blue { color: #2563eb; }
.card {
  background: var(--card);
  border-radius: 20px;
  padding: 20px 18px;
  box-shadow: 0 4px 18px rgba(15, 23, 42, 0.06);
  margin-bottom: 14px;
}
h1, h2, h3 { margin: 0 0 10px; font-weight: 800; letter-spacing: -0.02em; }
.flash {
  background: var(--ok-bg);
  color: var(--ok-ink);
  border-radius: 14px;
  padding: 12px 14px;
  font-weight: 600;
  margin-bottom: 12px;
  font-size: 14px;
}
.flash.error { background: var(--danger-bg); color: var(--danger-ink); }
.field { margin-bottom: 12px; }
label { display: block; font-size: 13px; font-weight: 700; margin-bottom: 6px; color: #1e293b; }
input, select, textarea {
  width: 100%;
  border: 1.5px solid var(--line);
  border-radius: 14px;
  padding: 13px 14px;
  font-size: 15px;
  background: #fff;
  color: var(--ink);
  outline: none;
}
input:focus, select:focus, textarea:focus { border-color: var(--primary); }
.btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  border: 0;
  border-radius: 14px;
  padding: 13px 16px;
  font-size: 15px;
  font-weight: 700;
  cursor: pointer;
  text-decoration: none;
}
.btn-primary { width: 100%; background: var(--primary); color: #fff; }
.btn-primary:hover { background: var(--primary-dark); }
.btn-soft { background: #dbeafe; color: var(--primary-dark); padding: 9px 14px; font-size: 14px; border-radius: 12px; }
.btn-ok { background: var(--ok-bg); color: var(--ok-ink); padding: 9px 14px; font-size: 14px; border-radius: 12px; }
.btn-warn { background: var(--danger-bg); color: var(--danger-ink); padding: 9px 14px; font-size: 14px; border-radius: 12px; }
.btn-gray { background: var(--soft); color: #334155; padding: 9px 14px; font-size: 14px; border-radius: 12px; }
.row-between { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
.item-row {
  display: grid;
  grid-template-columns: 1.8fr 0.65fr 1fr auto;
  gap: 8px;
  align-items: center;
  margin-bottom: 10px;
}
.summary-box {
  background: #f8fafc;
  border: 1px solid #e2e8f0;
  border-radius: 16px;
  padding: 14px;
  margin: 14px 0;
}
.pct-row { display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; margin: 10px 0 14px; }
.pct-btn {
  background: var(--soft);
  color: #334155;
  border: 0;
  border-radius: 12px;
  padding: 10px 0;
  font-weight: 700;
  font-size: 14px;
  cursor: pointer;
}
.order-card {
  border: 1px solid #e2e8f0;
  border-radius: 16px;
  padding: 14px;
  margin-bottom: 12px;
  background: #fff;
}
.badge {
  display: inline-block;
  padding: 3px 10px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 700;
  margin-left: 6px;
}
.badge.Pendiente { background: var(--warn-bg); color: var(--warn-ink); }
.badge.Pagada { background: var(--ok-bg); color: var(--ok-ink); }
.badge.Cancelada { background: var(--danger-bg); color: var(--danger-ink); }
.actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
.copy-box {
  display: flex;
  align-items: center;
  justify-content: space-between;
  border: 1.5px solid var(--line);
  border-radius: 16px;
  padding: 10px 12px;
  margin: 12px 0;
  background: #fff;
}
.copy-num { font-size: 20px; font-weight: 800; padding-left: 6px; }
.copy-btn { background: #0f172a; color: #fff; border: 0; border-radius: 12px; padding: 10px 16px; font-weight: 700; cursor: pointer; }
.plan-box { background: #f8fafc; border-radius: 14px; padding: 13px 14px; color: #334155; margin-bottom: 14px; font-size: 14px; }
.bottom-nav {
  position: fixed;
  left: 0; right: 0; bottom: 0;
  background: #fff;
  border-top: 1px solid #e2e8f0;
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  z-index: 40;
}
.nav-item {
  text-decoration: none;
  color: #334155;
  font-size: 14px;
  font-weight: 700;
  padding: 15px 4px;
  text-align: center;
  white-space: nowrap;
}
.nav-item.active { color: var(--primary); }
"""

AUTH_TPL = """<!doctype html><html lang="es"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Cotiza Pro GLOBAL</title><style>{{ css }}</style><link rel="manifest" href="/manifest.webmanifest?v=10"><link rel="apple-touch-icon" sizes="180x180" href="/static/apple-touch-icon.png?v=10"><meta name="theme-color" content="#0b0f17"><link rel="manifest" href="/static/manifest.json"><link rel="icon" type="image/png" sizes="192x192" href="/static/icons/icon-192.png"><link rel="apple-touch-icon" sizes="180x180" href="/static/icons/apple-touch-icon.png"></head><body>
<div class="wrap" style="padding-top:46px;">
  <div class="card" style="padding:26px 20px;">
    <div style="text-align:center;margin-bottom:18px;">
      <div style="display:inline-flex;align-items:center;gap:10px;justify-content:center;">
        <span style="font-size:34px;font-weight:900;color:#2563eb;letter-spacing:-0.03em;">Cotiza Pro</span>
        <span style="background:#0f172a;color:#facc15;font-size:12px;font-weight:900;padding:5px 10px;border-radius:999px;letter-spacing:0.06em;">GLOBAL</span>
      </div>
      <div style="color:#475569;font-size:15px;margin-top:8px;">Cotizaciones PDF, control de saldos y cobros por WhatsApp</div>
    </div>

    {% for cat, msg in get_flashed_messages(with_categories=true) %}
      <div class="flash {{ cat }}">{{ msg }}</div>
    {% endfor %}

    <div style="display:grid;grid-template-columns:1fr 1fr;gap:6px;background:#eef2f7;padding:5px;border-radius:16px;margin-bottom:18px;">
      <button type="button" id="tabLogin" onclick="setMode('login')" style="border:0;border-radius:12px;padding:12px;font-weight:800;font-size:15px;background:#fff;color:#2563eb;cursor:pointer;">Iniciar Sesión</button>
      <button type="button" id="tabRegister" onclick="setMode('register')" style="border:0;border-radius:12px;padding:12px;font-weight:800;font-size:15px;background:transparent;color:#334155;cursor:pointer;">Crear Cuenta</button>
    </div>

    <form method="post" action="{{ url_for('auth') }}">
      <input type="hidden" name="mode" id="modeInput" value="{{ mode }}">
      <div class="field">
        <label>Correo o celular de acceso</label>
        <input type="text" name="identifier" placeholder="Ej: 3151234567 o correo@ejemplo.co" required>
      </div>
      <div class="field" id="bizField" style="display:{{ 'block' if mode == 'register' else 'none' }};">
        <label>Nombre de tu negocio (opcional)</label>
        <input type="text" name="business_name" placeholder="Ej: Servicios del Valle">
      </div>
      <div class="field">
        <label>Contraseña</label>
        <input type="password" name="password" placeholder="Mínimo 4 caracteres" minlength="4" required>
      </div>
      <button type="submit" id="submitBtn" class="btn btn-primary">{{ 'Crear mi cuenta' if mode == 'register' else 'Entrar a mi cuenta' }}</button>
    </form>
  </div>
</div>
<script>
function setMode(m) {
  document.getElementById('modeInput').value = m;
  document.getElementById('bizField').style.display = m === 'register' ? 'block' : 'none';
  document.getElementById('submitBtn').textContent = m === 'register' ? 'Crear mi cuenta' : 'Entrar a mi cuenta';
  const l = document.getElementById('tabLogin');
  const r = document.getElementById('tabRegister');
  if (m === 'register') {
    r.style.background = '#fff'; r.style.color = '#2563eb';
    l.style.background = 'transparent'; l.style.color = '#334155';
  } else {
    l.style.background = '#fff'; l.style.color = '#2563eb';
    r.style.background = 'transparent'; r.style.color = '#334155';
  }
}
setMode("{{ mode }}");
</script><script>if("serviceWorker"in navigator){window.addEventListener("load",()=>navigator.serviceWorker.register("/sw.js",{scope:"/"}).catch(()=>{}));}</script>






<script>
/* COTIZA_PDF_WA_FINAL */
(function() {
  if (window.__cotizaPdfWaFinal) return;
  window.__cotizaPdfWaFinal = true;

  function cleanPhone(raw) {
    let d = (raw || "").replace(/\D+/g, "");
    if (!d) return "";
    if (d.length === 10 && d.startsWith("3")) d = "57" + d;
    return d;
  }

  function findPhone() {
    const inputs = document.querySelectorAll("input, textarea");
    for (const i of inputs) {
      const meta = ((i.name || "") + " " + (i.id || "") + " " + (i.placeholder || "")).toLowerCase();
      if (/cel|tel|phone|whatsapp|movil|móvil/.test(meta)) {
        const val = cleanPhone(i.value);
        if (val) return val;
      }
    }
    const m = (document.body.innerText || "").match(/(?:\+?57\s*)?3\d{2}[\s-]?\d{3}[\s-]?\d{4}/);
    return m ? cleanPhone(m[0]) : "";
  }

  function extractOrderCode(str) {
    const m = (str || "").match(/ORD-[A-Z0-9-]+/i);
    return m ? m[0].toUpperCase() : "";
  }

  function showBackupBar(pdfUrl, waUrl, file, fileName, msg) {
    const old = document.getElementById("cotiza-pdf-bar");
    if (old) old.remove();

    const bar = document.createElement("div");
    bar.id = "cotiza-pdf-bar";
    bar.style.cssText = "position:fixed;left:10px;right:10px;bottom:70px;z-index:999999;background:#0f172a;color:#fff;border:2px solid #16a34a;border-radius:14px;padding:10px 12px;display:flex;gap:8px;align-items:center;box-shadow:0 10px 28px rgba(0,0,0,.45);font-family:system-ui,sans-serif;";

    const openLink = document.createElement("a");
    openLink.href = pdfUrl;
    openLink.target = "_blank";
    openLink.rel = "noopener";
    openLink.textContent = "Ver PDF";
    openLink.style.cssText = "background:#2563eb;color:#fff;text-decoration:none;padding:9px 12px;border-radius:10px;font-weight:700;font-size:13px;white-space:nowrap;";

    const shareBtn = document.createElement("button");
    shareBtn.type = "button";
    shareBtn.textContent = "WhatsApp / Compartir";
    shareBtn.style.cssText = "flex:1;background:#16a34a;color:#fff;border:none;padding:9px 12px;border-radius:10px;font-weight:700;font-size:13px;cursor:pointer;";
    shareBtn.addEventListener("click", async () => {
      if (file && navigator.canShare && navigator.canShare({ files: [file] })) {
        try { await navigator.share({ title: fileName, text: msg, files: [file] }); return; } catch (_) {}
      }
      if (navigator.share) {
        try { await navigator.share({ title: fileName, text: msg, url: pdfUrl }); return; } catch (_) {}
      }
      window.open(waUrl, "_blank", "noopener");
    });

    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.textContent = "×";
    closeBtn.style.cssText = "background:none;border:none;color:#cbd5e1;font-size:22px;cursor:pointer;padding:0 4px;";
    closeBtn.addEventListener("click", () => bar.remove());

    bar.appendChild(openLink);
    bar.appendChild(shareBtn);
    bar.appendChild(closeBtn);
    document.body.appendChild(bar);
  }

  async function openAndSharePdf(rawHref, contextText, phone) {
    const code = extractOrderCode(contextText || rawHref || "");
    const href = rawHref || (code ? ("/orders/" + encodeURIComponent(code) + "/pdf") : "");
    if (!href) return;

    const absUrl = new URL(href, window.location.origin).href;
    const fileName = (code || "cotizacion") + ".pdf";
    const msg = (contextText || "Cotización lista")
      .replace(/\s+/g, " ")
      .replace(/(PDF|Marcar como pagada|Cancelar cotización|Descargar PDF y enviar por WhatsApp)/gi, "")
      .trim()
      .slice(0, 280);

    const phoneNum = cleanPhone(phone || findPhone());
    const waUrl = phoneNum
      ? ("https://wa.me/" + phoneNum + "?text=" + encodeURIComponent(msg + " - " + absUrl))
      : ("https://wa.me/?text=" + encodeURIComponent(msg + " - " + absUrl));

    window.open(absUrl, "_blank", "noopener");

    let file = null;
    try {
      const resp = await fetch(absUrl, { credentials: "same-origin" });
      if (resp.ok) {
        const blob = await resp.blob();
        file = new File([blob], fileName, { type: "application/pdf" });
      }
    } catch (_) {}

    showBackupBar(absUrl, waUrl, file, fileName, msg);
  }

  function makeGreenButton(onClick) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "cotiza-green-pdf-wa";
    btn.textContent = "Descargar PDF y enviar por WhatsApp";
    btn.style.cssText = "background:#16a34a;color:#fff;border:none;border-radius:10px;padding:9px 12px;font-weight:700;font-size:13px;cursor:pointer;margin-left:8px;display:inline-flex;align-items:center;";
    btn.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      onClick();
    });
    return btn;
  }

  function injectInOrders() {
    const links = Array.from(document.querySelectorAll("a[href]")).filter(a => {
      const txt = (a.innerText || a.textContent || "").trim().toLowerCase();
      const href = (a.getAttribute("href") || "").toLowerCase();
      return (txt === "pdf" || href.includes("pdf")) && !a.dataset.cotizaInjected;
    });

    links.forEach(a => {
      a.dataset.cotizaInjected = "1";
      const card = a.closest("article, .card, tr, li, div") || a.parentElement;
      if (!card || card.querySelector(".cotiza-green-pdf-wa")) return;
      const btn = makeGreenButton(() => openAndSharePdf(a.getAttribute("href"), card.innerText || "", findPhone()));
      a.insertAdjacentElement("afterend", btn);
    });
  }

  function monitorCreation() {
    const body = document.body.innerText || "";
    if (!/guardada|creada/i.test(body)) return;
    const code = extractOrderCode(body);
    if (!code) return;
    const key = "cotiza_auto_" + code;
    if (sessionStorage.getItem(key)) return;
    sessionStorage.setItem(key, "1");
    setTimeout(() => openAndSharePdf("", body, findPhone()), 500);
  }

  function tick() {
    injectInOrders();
    monitorCreation();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", tick);
  } else {
    tick();
  }
  new MutationObserver(tick).observe(document.documentElement, { childList: true, subtree: true });
})();
</script>


<!-- COTIZA_PDF_WA_DIRECT_V2 -->
<script>
(function(){
  if (window.__cotizaPdfWaDirectLoaded) return;
  window.__cotizaPdfWaDirectLoaded = true;

  function cleanPhone(raw){
    const d = String(raw || "").replace(/[^0-9]/g, "");
    if (!d) return "";
    if (d.length === 10 && d.startsWith("3")) return "57" + d;
    return d;
  }

  function extractCode(container){
    const txt = (container && container.innerText) || "";
    const m = txt.match(/\b(ORD-[A-Z0-9_-]+|COT-[A-Z0-9_-]+|#?\d{2,})\b/i);
    return m ? m[1].replace(/^#/, "") : "";
  }

  function findPdfUrl(container){
    if (!container) return "";
    const links = container.querySelectorAll("a[href]");
    for (const a of links){
      const h = a.getAttribute("href") || "";
      if (/pdf/i.test(h) || /pdf/i.test(a.textContent || "")) return h;
    }
    const code = extractCode(container);
    if (code && /^ORD-/i.test(code)) return "/orders/" + encodeURIComponent(code) + "/pdf";
    return "";
  }

  function buildWaHref(container, pdfUrl){
    const txt = (container && container.innerText) || "";
    const phoneMatch = txt.match(/(?:\+?\d[\d\s()-]{7,15})/);
    const phone = cleanPhone(phoneMatch ? phoneMatch[0] : "");
    const absPdf = pdfUrl ? new URL(pdfUrl, window.location.origin).href : window.location.href;
    const msg = encodeURIComponent("Hola, aqui tienes tu cotizacion en PDF: " + absPdf);
    return phone ? ("https://wa.me/" + phone + "?text=" + msg) : ("https://wa.me/?text=" + msg);
  }

  function injectButtons(){
    const cards = document.querySelectorAll("article, .card, .order-card, .quote-card, tr, .item, li");
    cards.forEach(card => {
      if (card.dataset.cotizaPdfWaDone === "1") return;
      const pdfUrl = findPdfUrl(card);
      if (!pdfUrl) return;
      const hasAction = /pdf|pagada|estado|cotiz/i.test(card.innerText || "");
      if (!hasAction) return;

      const wrap = document.createElement("div");
      wrap.className = "cotiza-pdf-wa-actions";
      wrap.style.cssText = "display:flex;flex-wrap:wrap;gap:8px;margin-top:8px;";

      const pdfBtn = document.createElement("a");
      pdfBtn.href = pdfUrl;
      pdfBtn.target = "_blank";
      pdfBtn.rel = "noopener";
      pdfBtn.textContent = "Descargar PDF";
      pdfBtn.style.cssText = "background:#15803d;color:#fff;padding:7px 12px;border-radius:8px;text-decoration:none;font-weight:600;font-size:13px;";

      const waBtn = document.createElement("a");
      waBtn.href = buildWaHref(card, pdfUrl);
      waBtn.target = "_blank";
      waBtn.rel = "noopener";
      waBtn.textContent = "Enviar por WhatsApp";
      waBtn.style.cssText = "background:#16a34a;color:#fff;padding:7px 12px;border-radius:8px;text-decoration:none;font-weight:600;font-size:13px;";

      wrap.appendChild(pdfBtn);
      wrap.appendChild(waBtn);
      card.appendChild(wrap);
      card.dataset.cotizaPdfWaDone = "1";
    });
  }

  const form = document.getElementById("quoteForm");
  if (form && !form.dataset.cotizaAutoPdfBound){
    form.dataset.cotizaAutoPdfBound = "1";
    form.addEventListener("submit", function(){
      sessionStorage.setItem("cotiza_open_latest_pdf", "1");
    });
  }

  function checkAutoOpenPdf(){
    if (sessionStorage.getItem("cotiza_open_latest_pdf") !== "1") return;
    sessionStorage.removeItem("cotiza_open_latest_pdf");
    const link = document.querySelector('a[href*="/pdf"]');
    if (link && link.href){
      window.open(link.href, "_blank", "noopener");
    }
  }

  const run = () => { injectButtons(); checkAutoOpenPdf(); };
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", run);
  } else {
    run();
  }
  new MutationObserver(injectButtons).observe(document.body || document.documentElement, {childList:true, subtree:true});
})();
</script>

</body></html>"""

SHELL_TPL = """<!doctype html><html lang="es"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Cotiza Pro GLOBAL</title><style>{{ css }}</style></head><body>
<div class="wrap">
  {% if tab != 'pro' %}
  <div class="kpis">
    <div class="kpi"><div class="kpi-label">Cobrado Mes</div><div class="kpi-val green">{{ kpis.paid_month }}</div></div>
    <div class="kpi"><div class="kpi-label">Por Cobrar</div><div class="kpi-val amber">{{ kpis.to_collect }}</div></div>
    <div class="kpi"><div class="kpi-label">Órdenes</div><div class="kpi-val blue">{{ kpis.orders_count }}</div></div>
  </div>
  {% endif %}

  {% for cat, msg in get_flashed_messages(with_categories=true) %}
    <div class="flash {{ cat }}">{{ msg }}</div>
  {% endfor %}

  {% if tab == 'cotizar' %}
    {% if limit_reached %}
      <div class="card" style="border:2px solid #2563eb;background:#eff6ff;">
        <h2 style="color:#1d4ed8;">Consigna al panel Pro</h2>
        <p style="color:#1e293b;font-size:15px;line-height:1.45;margin:6px 0 10px;">
          Ya completaste tus <strong>{{ free_limit }} cotizaciones gratis</strong>. Consigna <strong>{{ pro_price }}</strong> al Nequi <strong>{{ nequi_pro }}</strong> y sube la imagen del comprobante para activar <strong>1 mes (30 días) de cotizaciones ilimitadas</strong>.
        </p>
        <div class="copy-box">
          <span class="copy-num" id="nequiNum">{{ nequi_pro }}</span>
          <button type="button" class="copy-btn" onclick="copyNequi()">Copiar</button>
        </div>
        <a href="{{ url_for('pro') }}" class="btn btn-primary">Ir al panel Pro y subir comprobante</a>
      </div>
    {% else %}
      <div style="font-size:13px;color:#475569;font-weight:700;margin:0 0 10px;padding:0 4px;">
        Plan Gratis: {{ quotes_used }}/{{ free_limit }} cotizaciones usadas ({{ free_quotes_left }} restantes)
      </div>
    {% endif %}
    <div class="card">
      <h2>Nueva Cotización / Orden</h2>
      <form method="post" action="{{ url_for('create_quote') }}" id="quoteForm">
        <div class="field">
          <input type="text" name="client_name" placeholder="Nombre del cliente (Ej: Carlos Pérez)" required>
        </div>
        <div class="field">
          <input type="text" name="client_phone" placeholder="WhatsApp del cliente (Ej: 3151234567)">
        </div>
        <div class="field">
          <input type="text" name="job_title" placeholder="Trabajo a realizar (Ej: Mantenimiento Aire Acondicionado)" required>
        </div>

        <div class="row-between" style="margin:14px 0 10px;">
          <span style="font-size:12px;font-weight:800;color:#64748b;letter-spacing:0.05em;">MANO DE OBRA Y REPUESTOS</span>
          <button type="button" class="btn-soft" onclick="addItem()">+ Agregar ítem</button>
        </div>

        <div id="itemsBox">
          <div class="item-row">
            <input type="text" name="item_name[]" value="Mano de obra" required>
            <input type="number" name="item_qty[]" value="1" min="1" oninput="recalc()">
            <input type="number" name="item_price[]" value="80000" min="0" oninput="recalc()">
            <button type="button" class="btn-warn" onclick="removeItem(this)">×</button>
          </div>
        </div>

        <div class="summary-box">
          <div class="row-between" style="margin-bottom:10px;">
            <span style="font-size:16px;font-weight:700;">Total Cotización:</span>
            <span id="totalLbl" style="font-size:22px;font-weight:900;">$80.000</span>
          </div>
          <div class="row-between" style="gap:12px;">
            <label style="margin:0;font-size:15px;">Anticipo / Abono ($):</label>
            <input type="number" name="advance_amount" id="advInput" value="0" min="0" oninput="recalc()" style="max-width:170px;text-align:right;font-weight:800;">
          </div>
          <div class="pct-row">
            <button type="button" class="pct-btn" onclick="setPct(0)">0%</button>
            <button type="button" class="pct-btn" onclick="setPct(30)">30%</button>
            <button type="button" class="pct-btn" onclick="setPct(50)">50%</button>
            <button type="button" class="pct-btn" onclick="setPct(100)">100%</button>
          </div>
          <div class="row-between">
            <span style="font-size:16px;font-weight:700;">Saldo pendiente:</span>
            <span id="balanceLbl" style="font-size:22px;font-weight:900;color:#d97706;">$80.000</span>
          </div>
        </div>

        <button type="submit" class="btn btn-primary">Guardar y generar cotización</button>
      </form>
    </div>

  {% elif tab == 'ordenes' %}
    <div class="card">
      <h2>Órdenes y Cotizaciones</h2>
      {% if not quotes %}
        <p style="color:#64748b;">Aún no tienes cotizaciones. Crea la primera en <strong>+ Cotizar</strong>.</p>
      {% endif %}
      {% for q in quotes %}
        {% set bal = (q.total_amount - q.advance_amount) if (q.total_amount - q.advance_amount) > 0 else 0 %}
        <div class="order-card">
          <div class="row-between">
            <div>
              <div style="font-weight:800;font-size:16px;">{{ q.code }} —</div>
              <div style="font-weight:800;font-size:17px;">{{ q.client_name }} <span class="badge {{ q.status }}">{{ q.status }}</span></div>
            </div>
            <div style="font-weight:900;font-size:20px;">{{ fmt_money(q.total_amount, q.currency) }}</div>
          </div>
          <div style="color:#475569;font-size:14px;margin-top:6px;">
            {{ q.job_title }} | Anticipo: {{ fmt_money(q.advance_amount, q.currency) }} | Saldo: {{ fmt_money(bal, q.currency) }}
          </div>
          <div class="actions">
            <a class="btn-soft" href="{{ url_for('quote_pdf', quote_id=q.id) }}" target="_blank">PDF</a>
            {% if q.status != 'Pagada' %}
              <form method="post" action="{{ url_for('quote_status', quote_id=q.id) }}">
                <input type="hidden" name="status" value="Pagada">
                <button class="btn-ok" type="submit">Marcar como pagada</button>
              </form>
            {% endif %}
            {% if q.status != 'Cancelada' %}
              <form method="post" action="{{ url_for('quote_status', quote_id=q.id) }}">
                <input type="hidden" name="status" value="Cancelada">
                <button class="btn-warn" type="submit">Cancelar cotización</button>
              </form>
            {% endif %}
          </div>
        </div>
      {% endfor %}
    </div>

  {% elif tab == 'negocio' %}
    <div class="card">
      <h2>Datos de tu Negocio (Salen en el PDF)</h2>
      <form method="post" action="{{ url_for('save_business') }}">
        <div class="field">
          <label>Nombre comercial o tuyo</label>
          <input type="text" name="business_name" value="{{ ws.business_name }}" required>
        </div>
        <div class="field">
          <label>Teléfono / WhatsApp</label>
          <input type="text" name="phone" value="{{ ws.phone }}">
        </div>
        <div class="field">
          <label>Ciudad</label>
          <input type="text" name="city" value="{{ ws.city }}">
        </div>
        <div class="field">
          <label>Cuentas para recibir pagos (Nequi / Bancolombia)</label>
          <input type="text" name="payment_accounts" value="{{ ws.payment_accounts }}">
        </div>
        <div class="field">
          <label>Nota de garantía o condiciones</label>
          <textarea name="warranty_note" rows="3">{{ ws.warranty_note }}</textarea>
        </div>
        <div class="field">
          <label>Moneda</label>
          <select name="default_currency">
            <option value="COP" {{ 'selected' if ws.default_currency == 'COP' else '' }}>COP</option>
            <option value="USD" {{ 'selected' if ws.default_currency == 'USD' else '' }}>USD</option>
          </select>
        </div>
        <button type="submit" class="btn btn-primary">Guardar datos del negocio</button>
      </form>
      <form method="post" action="{{ url_for('logout') }}" style="margin-top:12px;">
        <button type="submit" class="btn btn-gray" style="width:100%;">Cerrar sesión</button>
      </form>
    </div>

  {% elif tab == 'pro' %}
    <div class="card">
      <h2>Cotiza Pro</h2>
      {% if limit_reached %}
        <div class="flash error">Consigna al panel Pro: ya usaste tus {{ free_limit }} cotizaciones gratis.</div>
      {% endif %}
      <p style="color:#334155;font-size:16px;line-height:1.45;">
        Consigna <strong>{{ pro_price }}</strong> por Nequi a este numero: <strong>{{ nequi_pro }}</strong>.
      </p>
      <div class="copy-box">
        <span class="copy-num" id="nequiNum">{{ nequi_pro }}</span>
        <button type="button" class="copy-btn" onclick="copyNequi()">Copiar</button>
      </div>
      <div class="plan-box">
        {% if pro_active %}
          Plan actual: <strong>Pro activo</strong> (hasta {{ user.pro_expires_at[:10] }}).
        {% else %}
          Plan actual: <strong>Gratis</strong> (activa 30 dias subiendo tu comprobante).
        {% endif %}
      </div>
      <form method="post" action="{{ url_for('activate_pro') }}" enctype="multipart/form-data">
        <div class="field">
          <input type="file" name="receipt" accept="image/*,.pdf" required>
        </div>
        <button type="submit" class="btn btn-primary">Subir imagen y activar 30 dias ilimitados</button>
      </form>
    </div>
  {% endif %}
</div>

<nav class="bottom-nav">
  <a class="nav-item {{ 'active' if tab == 'cotizar' else '' }}" href="{{ url_for('index') }}">+ Cotizar</a>
  <a class="nav-item {{ 'active' if tab == 'ordenes' else '' }}" href="{{ url_for('orders') }}">Órdenes</a>
  <a class="nav-item {{ 'active' if tab == 'negocio' else '' }}" href="{{ url_for('business') }}">Mi Negocio</a>
  <a class="nav-item {{ 'active' if tab == 'pro' else '' }}" href="{{ url_for('pro') }}">Pro</a>
</nav>

<script>
const CURR = "{{ ws.default_currency }}";
function fmtMoney(v) {
  const n = Math.max(0, Math.round(Number(v) || 0));
  const s = n.toString().replace(/\\B(?=(\\d{3})+(?!\\d))/g, ".");
  return CURR === "COP" ? "$" + s : "US$" + s;
}
function recalc() {
  let total = 0;
  document.querySelectorAll("#itemsBox .item-row").forEach(row => {
    const qty = Number(row.querySelector('input[name="item_qty[]"]').value) || 0;
    const price = Number(row.querySelector('input[name="item_price[]"]').value) || 0;
    total += qty * price;
  });
  const adv = Math.max(0, Number(document.getElementById("advInput")?.value) || 0);
  const bal = Math.max(0, total - adv);
  if (document.getElementById("totalLbl")) document.getElementById("totalLbl").textContent = fmtMoney(total);
  if (document.getElementById("balanceLbl")) document.getElementById("balanceLbl").textContent = fmtMoney(bal);
}
function setPct(pct) {
  let total = 0;
  document.querySelectorAll("#itemsBox .item-row").forEach(row => {
    const qty = Number(row.querySelector('input[name="item_qty[]"]').value) || 0;
    const price = Number(row.querySelector('input[name="item_price[]"]').value) || 0;
    total += qty * price;
  });
  const advInput = document.getElementById("advInput");
  if (advInput) advInput.value = Math.round(total * pct / 100);
  recalc();
}
function addItem() {
  const box = document.getElementById("itemsBox");
  const div = document.createElement("div");
  div.className = "item-row";
  div.innerHTML = '<input type="text" name="item_name[]" placeholder="Repuesto o servicio" required>' +
    '<input type="number" name="item_qty[]" value="1" min="1" oninput="recalc()">' +
    '<input type="number" name="item_price[]" value="0" min="0" oninput="recalc()">' +
    '<button type="button" class="btn-warn" onclick="removeItem(this)">×</button>';
  box.appendChild(div);
  recalc();
}
function removeItem(btn) {
  const box = document.getElementById("itemsBox");
  if (box.querySelectorAll(".item-row").length > 1) {
    btn.closest(".item-row").remove();
    recalc();
  }
}
function copyNequi() {
  const t = document.getElementById("nequiNum")?.textContent || "{{ nequi_pro }}";
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(t).catch(() => {});
  }
}
recalc();
</script></body></html>"""


@app.route("/auth", methods=["GET", "POST"])
def auth():
    mode = request.args.get("mode", "login")
    if request.method == "POST":
        mode = request.form.get("mode", "login")
        identifier = (request.form.get("identifier") or "").strip().lower()
        password = request.form.get("password") or ""
        biz_name = (request.form.get("business_name") or "").strip() or "Mi Negocio"

        if not identifier or len(password) < 4:
            flash("Ingresa tu correo o celular y una contraseña de mínimo 4 caracteres.", "error")
            return render_template_string(AUTH_TPL, css=BASE_CSS, mode=mode)

        db = get_db()
        if mode == "register":
            existing = db.execute("SELECT id FROM users WHERE identifier = ?", (identifier,)).fetchone()
            if existing:
                flash("Esa cuenta ya existe. Inicia sesión.", "error")
                return render_template_string(AUTH_TPL, css=BASE_CSS, mode="login")
            now = datetime.now().isoformat()
            cur = db.execute(
                "INSERT INTO users (identifier, password_hash, created_at) VALUES (?, ?, ?)",
                (identifier, generate_password_hash(password), now),
            )
            uid = cur.lastrowid
            db.execute(
                "INSERT INTO workspaces (user_id, business_name, city, warranty_note, default_currency) VALUES (?, ?, ?, ?, ?)",
                (uid, biz_name, "Cali", "Garantia de 180 dias sobre mano de obra.", "COP"),
            )
            db.commit()
            session["user_id"] = uid
            flash("Cuenta creada. Bienvenido a Cotiza Pro GLOBAL.", "ok")
            return redirect(url_for("index"))
        else:
            user = db.execute("SELECT * FROM users WHERE identifier = ?", (identifier,)).fetchone()
            if not user or not check_password_hash(user["password_hash"], password):
                flash("Credenciales incorrectas.", "error")
                return render_template_string(AUTH_TPL, css=BASE_CSS, mode="login")
            session["user_id"] = user["id"]
            flash("Bienvenido de nuevo.", "ok")
            return redirect(url_for("index"))

    return render_template_string(AUTH_TPL, css=BASE_CSS, mode=mode)


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("auth"))


@app.route("/")
@login_required
def index():
    kpis = get_kpis(g.user["id"], g.ws["default_currency"])
    quotes_used, free_quotes_left = get_quote_usage(g.user["id"])
    pro_active = is_pro_active(g.user)
    limit_reached = (not pro_active) and (quotes_used >= FREE_QUOTE_LIMIT)
    return render_template_string(
        SHELL_TPL, css=BASE_CSS, tab="cotizar", kpis=kpis, ws=g.ws, user=g.user,
        fmt_money=fmt_money, nequi_pro=NEQUI_PRO, pro_active=pro_active,
        quotes_used=quotes_used, free_quotes_left=free_quotes_left,
        limit_reached=limit_reached, free_limit=FREE_QUOTE_LIMIT, pro_price=fmt_money(PRO_PRICE_COP, "COP"),
    )


@app.post("/quotes")
@login_required
def create_quote():
    client_name = (request.form.get("client_name") or "").strip()
    client_phone = (request.form.get("client_phone") or "").strip()
    job_title = (request.form.get("job_title") or "").strip()
    adv = max(0, int(float(request.form.get("advance_amount") or 0)))

    names = request.form.getlist("item_name[]")
    qtys = request.form.getlist("item_qty[]")
    prices = request.form.getlist("item_price[]")

    items = []
    total = 0
    for i in range(max(len(names), len(qtys), len(prices))):
        name = (names[i] if i < len(names) else "Servicio").strip() or "Servicio"
        qty = max(1, int(float(qtys[i] if i < len(qtys) and qtys[i] else 1)))
        price = max(0, int(float(prices[i] if i < len(prices) and prices[i] else 0)))
        items.append({"name": name, "qty": qty, "price": price})
        total += qty * price

    quotes_used, _ = get_quote_usage(g.user["id"])
    if (not is_pro_active(g.user)) and (quotes_used >= FREE_QUOTE_LIMIT):
        flash("Alcanzaste el limite de 10 cotizaciones gratis. Consigna $14.900 al panel Pro y sube tu comprobante para 30 dias ilimitados.", "error")
        return redirect(url_for("pro"))

    if not client_name or not job_title:
        flash("Completa el nombre del cliente y el trabajo a realizar.", "error")
        return redirect(url_for("index"))

    code = f"ORD-{datetime.now().strftime('%Y%m%d%H%M%S')}{uuid.uuid4().hex[:2].upper()}"
    db = get_db()
    db.execute(
        """INSERT INTO quotes (user_id, code, client_name, client_phone, job_title, items_json,
           total_amount, advance_amount, status, currency, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'Pendiente', ?, ?)""",
        (g.user["id"], code, client_name, client_phone, job_title, json.dumps(items),
         total, min(adv, total), g.ws["default_currency"], datetime.now().isoformat()),
    )
    db.commit()
    flash(f"Cotización {code} guardada.", "ok")
    return redirect(url_for("orders"))


@app.route("/orders")
@login_required
def orders():
    quotes = get_db().execute(
        "SELECT * FROM quotes WHERE user_id = ? ORDER BY id DESC", (g.user["id"],)
    ).fetchall()
    kpis = get_kpis(g.user["id"], g.ws["default_currency"])
    quotes_used, free_quotes_left = get_quote_usage(g.user["id"])
    pro_active = is_pro_active(g.user)
    return render_template_string(
        SHELL_TPL, css=BASE_CSS, tab="ordenes", kpis=kpis, quotes=quotes, ws=g.ws, user=g.user,
        fmt_money=fmt_money, nequi_pro=NEQUI_PRO, pro_active=pro_active,
        quotes_used=quotes_used, free_quotes_left=free_quotes_left,
        limit_reached=(not pro_active) and (quotes_used >= FREE_QUOTE_LIMIT),
        free_limit=FREE_QUOTE_LIMIT, pro_price=fmt_money(PRO_PRICE_COP, "COP"),
    )


@app.post("/quotes/<int:quote_id>/status")
@login_required
def quote_status(quote_id):
    status = request.form.get("status")
    if status not in ("Pendiente", "Pagada", "Cancelada"):
        return redirect(url_for("orders"))
    paid_at = datetime.now().isoformat() if status == "Pagada" else None
    get_db().execute(
        "UPDATE quotes SET status = ?, paid_at = COALESCE(?, paid_at) WHERE id = ? AND user_id = ?",
        (status, paid_at, quote_id, g.user["id"]),
    )
    get_db().commit()
    flash(f"Estado actualizado a {status}.", "ok")
    return redirect(url_for("orders"))


@app.post("/quotes/<int:quote_id>/delete")
@login_required
def quote_delete(quote_id):
    get_db().execute("DELETE FROM quotes WHERE id = ? AND user_id = ?", (quote_id, g.user["id"]))
    get_db().commit()
    flash("Cotización eliminada.", "ok")
    return redirect(url_for("orders"))


@app.get("/quotes/<int:quote_id>/pdf")
@login_required
def quote_pdf(quote_id):
    q = get_db().execute("SELECT * FROM quotes WHERE id = ? AND user_id = ?", (quote_id, g.user["id"])).fetchone()
    if not q:
        return redirect(url_for("orders"))
    pdf_path = generate_quote_pdf(q, g.ws, g.user)
    return send_file(pdf_path, as_attachment=False, download_name=f"{q['code']}.pdf", mimetype="application/pdf")


@app.route("/business", methods=["GET", "POST"])
@login_required
def business():
    if request.method == "POST":
        return save_business()
    kpis = get_kpis(g.user["id"], g.ws["default_currency"])
    quotes_used, free_quotes_left = get_quote_usage(g.user["id"])
    pro_active = is_pro_active(g.user)
    return render_template_string(
        SHELL_TPL, css=BASE_CSS, tab="negocio", kpis=kpis, ws=g.ws, user=g.user,
        fmt_money=fmt_money, nequi_pro=NEQUI_PRO, pro_active=pro_active,
        quotes_used=quotes_used, free_quotes_left=free_quotes_left,
        limit_reached=(not pro_active) and (quotes_used >= FREE_QUOTE_LIMIT),
        free_limit=FREE_QUOTE_LIMIT, pro_price=fmt_money(PRO_PRICE_COP, "COP"),
    )


@app.post("/business/save")
@login_required
def save_business():
    db = get_db()
    db.execute(
        """UPDATE workspaces SET business_name = ?, phone = ?, city = ?,
           payment_accounts = ?, warranty_note = ?, default_currency = ?
           WHERE user_id = ?""",
        (
            (request.form.get("business_name") or "Mi Negocio").strip(),
            (request.form.get("phone") or "").strip(),
            (request.form.get("city") or "Cali").strip(),
            (request.form.get("payment_accounts") or "").strip(),
            (request.form.get("warranty_note") or "").strip(),
            request.form.get("default_currency") if request.form.get("default_currency") in ("COP", "USD") else "COP",
            g.user["id"],
        ),
    )
    db.commit()
    flash("Datos del negocio guardados.", "ok")
    return redirect(url_for("business"))


@app.route("/pro", methods=["GET", "POST"])
@login_required
def pro():
    if request.method == "POST":
        return activate_pro()
    kpis = get_kpis(g.user["id"], g.ws["default_currency"])
    quotes_used, free_quotes_left = get_quote_usage(g.user["id"])
    pro_active = is_pro_active(g.user)
    return render_template_string(
        SHELL_TPL, css=BASE_CSS, tab="pro", kpis=kpis, ws=g.ws, user=g.user,
        fmt_money=fmt_money, nequi_pro=NEQUI_PRO, pro_active=pro_active,
        quotes_used=quotes_used, free_quotes_left=free_quotes_left,
        limit_reached=(not pro_active) and (quotes_used >= FREE_QUOTE_LIMIT),
        free_limit=FREE_QUOTE_LIMIT, pro_price=fmt_money(PRO_PRICE_COP, "COP"),
    )


@app.post("/pro/activate")
@login_required
def activate_pro():
    file = request.files.get("receipt")
    if not file or not file.filename:
        flash("Selecciona un comprobante para activar 30 días.", "error")
        return redirect(url_for("pro"))
    safe_name = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}_{secure_filename(file.filename)}"
    file.save(RECEIPTS_DIR / safe_name)

    expires = (datetime.now() + timedelta(days=30)).isoformat()
    db = get_db()
    db.execute("UPDATE users SET pro_expires_at = ? WHERE id = ?", (expires, g.user["id"]))
    db.execute("INSERT INTO pro_receipts (user_id, filename, created_at) VALUES (?, ?, ?)", (g.user["id"], safe_name, datetime.now().isoformat()))
    db.commit()
    flash("Comprobante recibido. Plan Pro activado por 30 días.", "ok")
    return redirect(url_for("pro"))


@app.get("/health")
def health():
    return jsonify({"ok": True})


init_db()


@app.route("/manifest.webmanifest?v=10")
def pwa_manifest():
    import json
    payload = {
        "name": "Cotiza Pro GLOBAL",
        "short_name": "Cotiza Pro",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#0b0f17",
        "theme_color": "#0b0f17",
        "icons": [
            {"src": "/static/icon-192.png?v=10", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
            {"src": "/static/icon-512.png?v=10", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
        ],
    }
    return app.response_class(
        response=json.dumps(payload),
        mimetype="application/manifest+json",
    )


@app.route("/sw.js")
def pwa_sw():
    js = "self.addEventListener('install',e=>self.skipWaiting());self.addEventListener('activate',e=>e.waitUntil(self.clients.claim()));self.addEventListener('fetch',e=>{});"
    return app.response_class(response=js, mimetype="application/javascript")

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)

# === PWA_ROUTES_COTIZAPRO ===
from flask import send_from_directory, make_response

@app.route("/manifest.json")
def pwa_manifest_root():
    resp = make_response(send_from_directory("static", "manifest.json"))
    resp.headers["Content-Type"] = "application/manifest+json; charset=utf-8"
    resp.headers["Cache-Control"] = "no-cache"
    return resp

@app.route("/sw.js")
def pwa_sw_root():
    resp = make_response(send_from_directory("static", "sw.js"))
    resp.headers["Content-Type"] = "application/javascript; charset=utf-8"
    resp.headers["Service-Worker-Allowed"] = "/"
    resp.headers["Cache-Control"] = "no-cache"
    return resp

@app.route("/icon-192.png")
def pwa_icon_192():
    return send_from_directory("static", "icon-192.png", mimetype="image/png")

@app.route("/icon-512.png")
def pwa_icon_512():
    return send_from_directory("static", "icon-512.png", mimetype="image/png")

@app.route("/apple-touch-icon.png")
def pwa_apple_icon():
    return send_from_directory("static", "apple-touch-icon.png", mimetype="image/png")

# PWA_HEAD_INJECT_COTIZAPRO
@app.after_request
def pwa_inject_head(r):
 try:
  if r.status_code==200 and "text/html" in r.headers.get("Content-Type",""):
   b=r.get_data(as_text=True)
   if "rel=\"manifest\"" not in b and "</head>" in b:
    t="<link rel=\"manifest\" href=\"/manifest.json\"><link rel=\"apple-touch-icon\" sizes=\"180x180\" href=\"/apple-touch-icon.png\"><meta name=\"theme-color\" content=\"#0f172a\"><script>if(\"serviceWorker\" in navigator){window.addEventListener(\"load\",()=>navigator.serviceWorker.register(\"/sw.js\",{scope:\"/\"}).catch(()=>{}));}</script>"
    r.set_data(b.replace("</head>",t+"</head>",1))
 except Exception:
  pass
 return r

# === PWA_COTIZAPRO_CLEAN ===
from flask import send_from_directory, make_response

@app.route("/manifest.json")
def pwa_manifest_json():
    resp = make_response(send_from_directory("static", "manifest.json"))
    resp.headers["Content-Type"] = "application/manifest+json; charset=utf-8"
    resp.headers["Cache-Control"] = "no-cache"
    return resp

@app.route("/sw.js")
def pwa_sw_js():
    resp = make_response(send_from_directory("static", "sw.js"))
    resp.headers["Content-Type"] = "application/javascript; charset=utf-8"
    resp.headers["Service-Worker-Allowed"] = "/"
    resp.headers["Cache-Control"] = "no-cache"
    return resp

@app.route("/icon-192.png")
def pwa_icon_192_png():
    return send_from_directory("static", "icon-192.png", mimetype="image/png")

@app.route("/icon-512.png")
def pwa_icon_512_png():
    return send_from_directory("static", "icon-512.png", mimetype="image/png")

@app.route("/apple-touch-icon.png")
def pwa_apple_icon_png():
    return send_from_directory("static", "apple-touch-icon.png", mimetype="image/png")

@app.after_request
def pwa_inject_head_clean(response):
    try:
        ct = response.headers.get("Content-Type", "")
        if response.status_code in (200, 302) and "text/html" in ct:
            html = response.get_data(as_text=True)
            if "/manifest.json" not in html:
                tags = (
                    '<link rel="manifest" href="/manifest.json">'
                    '<link rel="icon" type="image/png" sizes="192x192" href="/icon-192.png">'
                    '<link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png">'
                    '<meta name="theme-color" content="#0f172a">'
                    '<script>if("serviceWorker" in navigator){window.addEventListener("load",()=>navigator.serviceWorker.register("/sw.js",{scope:"/"}).catch(()=>{}));}</script>'
                )
                if "</head>" in html:
                    html = html.replace("</head>", tags + "</head>", 1)
                elif "<body" in html:
                    html = html.replace("<body", tags + "<body", 1)
                else:
                    html = tags + html
                response.set_data(html)
    except Exception:
        pass
    return response
