# -*- coding: utf-8 -*-
"""V6.79 — header banner of the potential-customers screens (kanban + list)."""
from datetime import date
from html import escape

from odoo import fields, http
from odoo.http import request

OPEN_STATES = ['new', 'interested', 'follow_up', 'maybe']


class YCCLeadBanner(http.Controller):

    @http.route('/ycc/leads/banner', type='json', auth='user')
    def leads_banner(self, **kw):
        env = request.env
        if not env.user.has_group('yousentech_car_appointments.group_ycc_lead'):
            return {'html': ''}
        Lead = env['ycc.lead']
        today = fields.Date.context_today(env.user)
        month_start = date(today.year, today.month, 1)
        due = Lead.search_count([('is_due', '=', True)])
        overdue = Lead.search_count([('is_overdue', '=', True)])
        open_ = Lead.search_count([('state', 'in', OPEN_STATES)])
        new_today = Lead.search_count([('received_date', '=', fields.Date.to_string(today))])
        month = Lead.search([('received_date', '>=', fields.Date.to_string(month_start))])
        booked = len(month.filtered(lambda l: l.state == 'booked'))
        rate = int(round(100.0 * booked / len(month))) if month else 0

        def tile(icon, label, value, tone, sub=''):
            return ('<div class="ycc-lb-tile is-%s"><span class="ycc-lb-icon"><i class="fa %s"></i></span>'
                    '<div><strong>%s</strong><small>%s</small>%s</div></div>'
                    % (tone, icon, escape(str(value)), escape(label),
                       ('<em>%s</em>' % escape(sub)) if sub else ''))

        html = ('<div class="ycc-lead-banner">'
                '<div class="ycc-lb-head"><div class="ycc-lb-title"><i class="fa fa-user-plus"></i>'
                '<div><h2>العملاء المحتملون</h2><p>متابعة عملاء الوكالات قبل الحجز — لا يؤثرون على الطاقة الاستيعابية حتى يتحولوا إلى حجز.</p></div></div></div>'
                '<div class="ycc-lb-tiles">%s%s%s%s%s</div></div>') % (
            tile('fa-phone', 'مستحق الاتصال الآن', due, 'due'),
            tile('fa-exclamation-triangle', 'متأخر', overdue, 'late' if overdue else 'muted'),
            tile('fa-inbox', 'استُلم اليوم', new_today, 'new'),
            tile('fa-hourglass-half', 'تحت المتابعة', open_, 'open'),
            tile('fa-calendar-check-o', 'تحوّل لحجز هذا الشهر', booked, 'booked', 'نسبة التحويل %s%%' % rate),
        )
        return {'html': html}
