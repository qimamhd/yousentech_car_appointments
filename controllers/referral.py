# -*- coding: utf-8 -*-
"""V6.75 — public referral page (only when the program shares a web page)."""
from html import escape

from odoo import fields, http
from odoo.http import request

PAGE = """<!DOCTYPE html><html lang="ar" dir="rtl"><head><meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/><title>{program}</title>
<style>
body{{margin:0;font-family:Tahoma,'Segoe UI',Arial,sans-serif;background:#f4f5fb;color:#1f2430;display:flex;min-height:100vh;align-items:center;justify-content:center;padding:16px;box-sizing:border-box}}
.card{{background:#fff;max-width:420px;width:100%;border-radius:20px;box-shadow:0 10px 30px rgba(40,40,90,.12);overflow:hidden;text-align:center}}
.top{{background:#5957ce;color:#fff;padding:26px 20px}}.top h1{{margin:0;font-size:22px}}.top p{{margin:8px 0 0;opacity:.9;font-size:14px}}
.body{{padding:22px 20px 26px}}.benefit{{font-size:20px;font-weight:700;color:#0b8a5f;margin:4px 0 18px}}
.code{{display:inline-block;font-size:26px;letter-spacing:3px;font-weight:700;border:2px dashed #5957ce;color:#3d3b9e;border-radius:12px;padding:10px 22px;direction:ltr}}
.hint{{color:#5b6270;font-size:13.5px;line-height:1.8;margin-top:16px}}.muted{{color:#9aa1ad;font-size:12px;margin-top:14px}}
.off{{color:#a61e1e;font-weight:700}}
</style></head><body><div class="card"><div class="top"><h1>{program}</h1><p>دعوة من {referrer}</p></div>
<div class="body">{content}</div></div></body></html>"""


class YCCReferralPage(http.Controller):

    @http.route('/ycc/referral/<string:code>', type='http', auth='public', website=False, csrf=False)
    def referral_page(self, code, **kw):
        env = request.env
        code_rec = env['ycc.referral.code'].sudo().search([('name', '=', (code or '').strip().upper())], limit=1)
        cfg = env['ycc.referral.config'].sudo()._get(code_rec.company_id) if code_rec else False
        if not code_rec or not cfg or cfg.delivery_mode != 'page':
            return request.not_found()
        error = code_rec._usable_error(cfg) if cfg.program_active else 'البرنامج متوقف حاليًا.'
        first_name = (code_rec.partner_id.name or '').split(' ')[0]
        if error:
            content = '<p class="off">هذه الدعوة غير صالحة حاليًا.</p>'
        else:
            expiry = ('<div class="muted">صالحة حتى %s</div>' % escape(fields.Date.to_string(code_rec.expires_on))) if code_rec.expires_on else ''
            content = ('<div>هديتك عند أول زيارة</div><div class="benefit">%s</div><div class="code">%s</div>'
                       '<div class="hint">اذكر هذا الكود عند حجز موعدك أو عند وصولك للفرع.</div>%s'
                       % (escape(cfg._benefit_text()), escape(code_rec.name), expiry))
        html = PAGE.format(program=escape(cfg.name or ''), referrer=escape(first_name or 'صديقك'), content=content)
        return request.make_response(html, headers=[('Content-Type', 'text/html; charset=utf-8')])
