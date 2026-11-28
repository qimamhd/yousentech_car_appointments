# -*- coding: utf-8 -*-
"""V6.76 — Potential customers (العملاء المحتملون).

Customers handed over by agencies (or any other source) are followed up here
*before* they become bookings, so they never consume branch capacity.

Flow: import / add → call (outcome) → follow-up date or no-answer retry →
convert to booking (the lead becomes «تم الحجز» and links to it) or close as
«غير مهتم» / «تعذر التواصل».
"""
import base64
import csv
import io
import re
from datetime import datetime, time, timedelta

import pytz

from odoo import api, fields, models, _
from odoo.exceptions import UserError, ValidationError

LEAD_GROUP = 'yousentech_car_appointments.group_ycc_lead'
LEAD_MANAGER_GROUP = 'yousentech_car_appointments.group_ycc_lead_manager'

LEAD_STATES = [
    ('new', 'جديد'),
    ('interested', 'مهتم'),
    ('follow_up', 'يحتاج متابعة'),
    ('maybe', 'محتمل'),
    ('booked', 'تم الحجز'),
    ('not_interested', 'غير مهتم'),
    ('unreachable', 'تعذر التواصل'),
]
OPEN_STATES = ('new', 'interested', 'follow_up', 'maybe')
LOST_REASONS = [
    ('installed_elsewhere', 'ركّب الخدمة في مكان آخر'),
    ('price', 'السعر غير مناسب'),
    ('not_now', 'غير مهتم حاليًا'),
    ('no_car', 'باع السيارة / لا يملكها'),
    ('wrong_number', 'رقم خاطئ'),
    ('other', 'سبب آخر'),
]
OUTCOMES = [
    ('book', 'مهتم — احجز الآن'),
    ('interested', 'مهتم — يتابع لاحقًا'),
    ('callback', 'مشغول — اتصل لاحقًا'),
    ('maybe', 'محتمل'),
    ('no_answer', 'لم يرد'),
    ('not_interested', 'غير مهتم'),
]
OUTCOME_STATE = {'book': 'interested', 'interested': 'interested', 'callback': 'follow_up',
                 'maybe': 'maybe', 'not_interested': 'not_interested'}
CHANNELS = [('call', 'اتصال'), ('whatsapp', 'واتساب'), ('sms', 'رسالة')]

HEADER_ALIASES = {
    'name': ('الاسم', 'اسم العميل', 'العميل', 'name', 'customer', 'customer name'),
    'phone': ('الجوال', 'رقم الجوال', 'الهاتف', 'رقم الهاتف', 'جوال', 'phone', 'mobile', 'phone number'),
    'car': ('السيارة', 'نوع السيارة', 'الموديل', 'car', 'vehicle', 'model'),
    'plate': ('اللوحة', 'لوحة السيارة', 'رقم اللوحة', 'plate'),
    'note': ('ملاحظات', 'ملاحظة', 'note', 'notes'),
}


def _allowed_custom_branches(env):
    user = env.user
    return user.allowed_branch_ids if 'allowed_branch_ids' in user._fields else env['custom.branches'].search([])


def _default_custom_branch(env):
    allowed = _allowed_custom_branches(env)
    own = env.user.branch_id if 'branch_id' in env.user._fields and env.user._fields['branch_id'].comodel_name == 'custom.branches' else False
    return (own if own and own in allowed else allowed[:1]).id or False


def normalize_phone(raw):
    """Return 05XXXXXXXX when possible (accepts +9665…, 009665…, 9665…, 5…)."""
    digits = re.sub(r'\D', '', str(raw or ''))
    if digits.endswith('.0'):
        digits = digits[:-2]
    for prefix in ('00966', '966'):
        if digits.startswith(prefix):
            digits = digits[len(prefix):]
            break
    if len(digits) == 9 and digits.startswith('5'):
        digits = '0' + digits
    return digits


class YCCCustomBranchLeadSettings(models.Model):
    """V6.78: potential-customer settings live on the official branch table."""
    _inherit = 'custom.branches'

    ycc_lead_max_attempts = fields.Integer(string='محاولات «لم يرد» قبل «تعذر التواصل»', default=3)
    ycc_lead_retry_days = fields.Integer(string='إعادة المحاولة بعد (أيام)', default=1,
                                     help='عند «لم يرد» يعود العميل المحتمل للمتابعة بعد هذا العدد من الأيام.')


class YCCLead(models.Model):
    _name = 'ycc.lead'
    _description = 'عميل محتمل'
    _inherit = ['mail.thread']
    _order = 'is_open desc, next_call_at asc, id desc'

    name = fields.Char(string='اسم العميل', required=True, tracking=True)
    phone = fields.Char(string='الجوال', required=True, index=True, tracking=True)
    partner_id = fields.Many2one('res.partner', string='جهة الاتصال', tracking=True,
                                 help='تُربط تلقائيًا إذا كان الرقم مسجلًا لعميل، أو تُنشأ عند التحويل إلى حجز.')
    agency_id = fields.Many2one('wo.agency', string='الوكالة / المصدر', tracking=True, index=True)
    source_note = fields.Char(string='تفاصيل المصدر', help='مثال: معرض الرياض، إعلان سناب، توصية…')
    received_date = fields.Date(string='تاريخ الاستلام', default=fields.Date.context_today, index=True)
    custom_branch_id = fields.Many2one('custom.branches', string='الفرع', required=True, index=True,
                                       default=lambda self: _default_custom_branch(self.env),
                                       domain=lambda self: [('id', 'in', _allowed_custom_branches(self.env).ids)])
    company_id = fields.Many2one('res.company', string='الشركة', default=lambda self: self.env.company)
    user_id = fields.Many2one('res.users', string='الموظف المسؤول', default=lambda self: self.env.user,
                              tracking=True, index=True)
    car_type_id = fields.Many2one('wo.car.types', string='نوع السيارة')
    car_desc = fields.Char(string='السيارة (كما وردت)')
    vehicle_plate = fields.Char(string='لوحة السيارة')
    service_id = fields.Many2one('ycc.service', string='الخدمة المهتم بها')
    note = fields.Text(string='ملاحظات')

    state = fields.Selection(LEAD_STATES, string='الحالة', default='new', required=True, tracking=True,
                             index=True, group_expand='_expand_states')
    is_open = fields.Boolean(compute='_compute_is_open', store=True, string='مفتوح')
    next_call_at = fields.Datetime(string='موعد الاتصال القادم', default=fields.Datetime.now, tracking=True, index=True)
    attempts = fields.Integer(string='محاولات بدون رد', default=0, readonly=True)
    last_call_at = fields.Datetime(string='آخر تواصل', readonly=True)
    last_outcome = fields.Selection(OUTCOMES, string='نتيجة آخر تواصل', readonly=True)
    calls_count = fields.Integer(compute='_compute_calls_count', string='الاتصالات')
    lost_reason = fields.Selection(LOST_REASONS, string='سبب عدم الاهتمام', tracking=True)
    lost_note = fields.Char(string='تفاصيل السبب')
    call_ids = fields.One2many('ycc.lead.call', 'lead_id', string='سجل التواصل', readonly=True)
    appointment_id = fields.Many2one('ycc.appointment', string='الحجز', readonly=True, copy=False, tracking=True)
    appointment_state = fields.Selection(related='appointment_id.state', string='حالة الحجز')
    booked_at = fields.Datetime(string='تاريخ التحويل لحجز', readonly=True, copy=False)
    is_due = fields.Boolean(compute='_compute_due', search='_search_due', string='مستحق الاتصال')
    is_overdue = fields.Boolean(compute='_compute_due', search='_search_overdue', string='متأخر')
    duplicate_info = fields.Char(compute='_compute_duplicate_info', string='تنبيه تكرار')
    active = fields.Boolean(default=True)

    @api.model
    def _expand_states(self, states, domain, order):
        return [key for key, _label in LEAD_STATES]

    @api.depends('state')
    def _compute_is_open(self):
        for rec in self:
            rec.is_open = rec.state in OPEN_STATES

    def _compute_calls_count(self):
        for rec in self:
            rec.calls_count = len(rec.call_ids)

    def _today_start_utc(self):
        tz = pytz.timezone(self.env.user.tz or 'Asia/Riyadh')
        local_midnight = tz.localize(datetime.combine(fields.Date.context_today(self), time.min))
        return local_midnight.astimezone(pytz.utc).replace(tzinfo=None)

    def _compute_due(self):
        now = fields.Datetime.now()
        today_start = self._today_start_utc()
        for rec in self:
            open_ = rec.state in OPEN_STATES
            rec.is_due = open_ and (not rec.next_call_at or rec.next_call_at <= now)
            rec.is_overdue = open_ and bool(rec.next_call_at) and rec.next_call_at < today_start

    def _search_due(self, operator, value):
        domain = [('state', 'in', OPEN_STATES), '|', ('next_call_at', '=', False),
                  ('next_call_at', '<=', fields.Datetime.now())]
        positive = (operator == '=' and value) or (operator == '!=' and not value)
        return domain if positive else [('id', 'not in', self.search(domain).ids)]

    def _search_overdue(self, operator, value):
        domain = [('state', 'in', OPEN_STATES), ('next_call_at', '!=', False),
                  ('next_call_at', '<', self._today_start_utc())]
        positive = (operator == '=' and value) or (operator == '!=' and not value)
        return domain if positive else [('id', 'not in', self.search(domain).ids)]

    @api.depends('phone')
    def _compute_duplicate_info(self):
        Appt = self.env['ycc.appointment'].sudo()
        for rec in self:
            info = []
            phone = normalize_phone(rec.phone)
            if phone:
                others = self.sudo().search([('phone', '=', phone), ('id', '!=', rec._origin.id or 0),
                                             ('state', 'in', OPEN_STATES)])
                if others:
                    info.append(_('الرقم موجود في %s عميل محتمل مفتوح آخر') % len(others))
                bookings = Appt.search_count([('phone', '=', phone), ('state', 'not in', ('cancelled', 'expired')),
                                              ('id', '!=', rec.appointment_id.id or 0)])
                if bookings:
                    info.append(_('للرقم %s حجز سابق في نظام المواعيد') % bookings)
            rec.duplicate_info = ' · '.join(info) or False

    @api.constrains('phone')
    def _check_phone(self):
        for rec in self:
            if not re.fullmatch(r'05[0-9]{8}', rec.phone or ''):
                raise ValidationError(_('رقم الجوال يجب أن يبدأ بـ 05 ويتكون من 10 أرقام (مثال: 05XXXXXXXX).'))

    def _match_partner(self, phone):
        Partner = self.env['res.partner'].sudo()
        variants = {phone, '+966' + phone[1:], '966' + phone[1:], phone[1:]}
        return Partner.search(['|', ('mobile', 'in', list(variants)), ('phone', 'in', list(variants))], limit=1)

    @api.model
    def create(self, vals):
        if vals.get('phone'):
            vals['phone'] = normalize_phone(vals['phone'])
            if not vals.get('partner_id'):
                partner = self._match_partner(vals['phone'])
                if partner:
                    vals['partner_id'] = partner.id
        return super().create(vals)

    def write(self, vals):
        if vals.get('phone'):
            vals['phone'] = normalize_phone(vals['phone'])
        if 'user_id' in vals and not self.env.user.has_group(LEAD_MANAGER_GROUP):
            if any(rec.user_id and rec.user_id != self.env.user for rec in self):
                raise UserError(_('تغيير الموظف المسؤول عن عميل محتمل لموظف آخر يحتاج صلاحية «العملاء المحتملون — إدارة».'))
        return super().write(vals)

    def unlink(self):
        if not self.env.user.has_group(LEAD_MANAGER_GROUP):
            raise UserError(_('حذف العملاء المحتملين يحتاج صلاحية «العملاء المحتملون — إدارة».'))
        return super().unlink()

    # ---------------------------------------------------------------- actions
    def action_open_call_wizard(self):
        self.ensure_one()
        if self.state not in OPEN_STATES:
            raise UserError(_('هذا العميل المحتمل مغلق (%s). أعد فتحه أولًا.') % dict(LEAD_STATES)[self.state])
        view = self.env.ref('yousentech_car_appointments.view_ycc_lead_call_wizard_form')
        return {'type': 'ir.actions.act_window', 'name': _('تواصل — %s') % self.name,
                'res_model': 'ycc.lead.call.wizard', 'view_mode': 'form', 'views': [(view.id, 'form')],
                'target': 'new', 'context': {'ycc_lead_id': self.id}}

    def _ensure_partner(self):
        self.ensure_one()
        if not self.partner_id:
            partner = self._match_partner(self.phone) or self.env['res.partner'].sudo().create(
                {'name': self.name, 'mobile': self.phone})
            self.partner_id = partner.id
        return self.partner_id

    def action_create_booking(self):
        self.ensure_one()
        if not self.env['ycc.appointment']._ycc_can_book():
            raise UserError(_('التحويل إلى حجز يحتاج صلاحية «موظف الحجوزات».'))
        if self.appointment_id and self.appointment_id.state not in ('cancelled', 'expired', 'no_show'):
            return {'type': 'ir.actions.act_window', 'res_model': 'ycc.appointment', 'res_id': self.appointment_id.id,
                    'view_mode': 'form', 'target': 'current'}
        if self.state not in OPEN_STATES and self.state != 'booked':
            raise UserError(_('أعد فتح العميل المحتمل قبل تحويله إلى حجز.'))
        config = self._booking_config()
        view = self.env.ref('yousentech_car_appointments.view_ycc_lead_booking_wizard_form')
        return {'type': 'ir.actions.act_window', 'name': _('حجز موعد — %s') % self.name,
                'res_model': 'ycc.lead.booking.wizard', 'view_mode': 'form', 'views': [(view.id, 'form')],
                'target': 'new', 'context': {'default_lead_id': self.id, 'default_config_id': config.id}}

    def _booking_config(self):
        """Appointment configuration (capacity / slots) of the lead's official branch."""
        self.ensure_one()
        config = self.env['ycc.branch'].search([('branch_id', '=', self.custom_branch_id.id), ('active', '=', True)], limit=1)
        if not config:
            raise UserError(_('لا يوجد إعداد مواعيد للفرع %s. أضفه من «تهيئة نظام المواعيد».') % self.custom_branch_id.display_name)
        return config

    def action_reopen(self):
        if not self.env.user.has_group(LEAD_MANAGER_GROUP):
            raise UserError(_('إعادة فتح العميل المحتمل تحتاج صلاحية «العملاء المحتملون — إدارة».'))
        for rec in self:
            rec.write({'state': 'follow_up', 'attempts': 0, 'next_call_at': fields.Datetime.now(),
                       'lost_reason': False, 'lost_note': False})
        return True

    def action_view_appointment(self):
        self.ensure_one()
        return {'type': 'ir.actions.act_window', 'res_model': 'ycc.appointment', 'res_id': self.appointment_id.id,
                'view_mode': 'form', 'target': 'current'}

    def _mark_booked(self, appointment):
        for rec in self.sudo():
            rec.write({'state': 'booked', 'appointment_id': appointment.id, 'booked_at': fields.Datetime.now(),
                       'next_call_at': False})
            rec.message_post(body=_('تحوّل إلى حجز: %s') % appointment.name)


class YCCLeadCall(models.Model):
    _name = 'ycc.lead.call'
    _description = 'تواصل مع عميل محتمل'
    _order = 'create_date desc, id desc'
    _rec_name = 'lead_id'

    lead_id = fields.Many2one('ycc.lead', string='العميل المحتمل', required=True, ondelete='cascade', index=True)
    custom_branch_id = fields.Many2one(related='lead_id.custom_branch_id', store=True, string='الفرع')
    agency_id = fields.Many2one(related='lead_id.agency_id', store=True, string='الوكالة / المصدر')
    user_id = fields.Many2one('res.users', string='الموظف', default=lambda self: self.env.user, readonly=True)
    outcome = fields.Selection(OUTCOMES, string='النتيجة', required=True, readonly=True)
    channel = fields.Selection(CHANNELS, string='القناة', readonly=True)
    next_call_at = fields.Datetime(string='المتابعة القادمة', readonly=True)
    note = fields.Text(string='ملاحظات', readonly=True)
    create_date = fields.Datetime(string='الوقت', readonly=True)


class YCCLeadCallWizard(models.TransientModel):
    _name = 'ycc.lead.call.wizard'
    _description = 'تسجيل تواصل مع عميل محتمل'

    def _default_lead(self):
        return self.env['ycc.lead'].browse(self.env.context.get('ycc_lead_id'))

    lead_id = fields.Many2one('ycc.lead', required=True, default=_default_lead, readonly=True)
    name = fields.Char(related='lead_id.name')
    phone = fields.Char(related='lead_id.phone')
    agency_id = fields.Many2one(related='lead_id.agency_id')
    car_desc = fields.Char(related='lead_id.car_desc')
    attempts = fields.Integer(related='lead_id.attempts')
    lead_state = fields.Selection(related='lead_id.state')
    outcome = fields.Selection(OUTCOMES, string='نتيجة التواصل', required=True)
    channel = fields.Selection(CHANNELS, string='قناة التواصل', default='call', required=True)
    next_call_at = fields.Datetime(string='موعد الاتصال القادم')
    lost_reason = fields.Selection(LOST_REASONS, string='السبب')
    note = fields.Text(string='ملاحظات')

    @api.onchange('outcome')
    def _onchange_outcome(self):
        now = fields.Datetime.now()
        if self.outcome == 'callback':
            self.next_call_at = now + timedelta(hours=2)
        elif self.outcome == 'interested':
            self.next_call_at = now + timedelta(days=1)
        elif self.outcome == 'maybe':
            self.next_call_at = now + timedelta(days=3)
        else:
            self.next_call_at = False

    def action_apply(self):
        self.ensure_one()
        lead = self.lead_id
        if not self.env.user.has_group(LEAD_GROUP):
            raise UserError(_('تسجيل التواصل يحتاج صلاحية «العملاء المحتملون — متابعة».'))
        if lead.state not in OPEN_STATES:
            raise UserError(_('هذا العميل المحتمل مغلق.'))
        if not self.outcome:
            raise UserError(_('اختر نتيجة التواصل.'))
        if self.outcome == 'book' and not self.env['ycc.appointment']._ycc_can_book():
            raise UserError(_('«احجز الآن» يحتاج صلاحية «موظف الحجوزات». اختر «مهتم — يتابع لاحقًا» ليتولى موظف الحجوزات الحجز.'))
        now = fields.Datetime.now()
        vals = {'last_call_at': now, 'last_outcome': self.outcome}
        next_call = self.next_call_at
        if self.outcome in ('interested', 'callback', 'maybe'):
            if not next_call:
                raise UserError(_('حدد موعد الاتصال القادم.'))
            if next_call < now - timedelta(minutes=5):
                raise UserError(_('موعد الاتصال القادم يجب أن يكون في المستقبل.'))
        if self.outcome == 'not_interested' and not self.lost_reason:
            raise UserError(_('اختر سبب عدم الاهتمام.'))
        if self.outcome == 'no_answer':
            branch = lead.custom_branch_id
            attempts = lead.attempts + 1
            max_attempts = branch.ycc_lead_max_attempts or 3
            vals['attempts'] = attempts
            if attempts >= max_attempts:
                vals.update(state='unreachable', next_call_at=False)
            else:
                next_call = now + timedelta(days=branch.ycc_lead_retry_days or 1)
                vals['next_call_at'] = next_call
        elif self.outcome == 'not_interested':
            vals.update(state='not_interested', next_call_at=False, lost_reason=self.lost_reason,
                        lost_note=(self.note or '').strip()[:250] or False)
        else:
            vals.update(state=OUTCOME_STATE[self.outcome], attempts=0,
                        next_call_at=next_call if self.outcome != 'book' else now)
        lead.write(vals)
        self.env['ycc.lead.call'].create({
            'lead_id': lead.id, 'outcome': self.outcome, 'channel': self.channel,
            'next_call_at': vals.get('next_call_at') or False, 'note': (self.note or '').strip() or False,
        })
        if self.outcome == 'book':
            return lead.action_create_booking()
        return {'type': 'ir.actions.act_window_close'}


class YCCLeadBookingWizard(models.TransientModel):
    """V6.79: pick the day and the reception period, then the booking is created directly
    (provisional, with the branch hold) so the time is never lost on the way."""
    _name = 'ycc.lead.booking.wizard'
    _description = 'حجز موعد لعميل محتمل'

    lead_id = fields.Many2one('ycc.lead', required=True, readonly=True)
    name = fields.Char(related='lead_id.name')
    phone = fields.Char(related='lead_id.phone')
    custom_branch_id = fields.Many2one(related='lead_id.custom_branch_id')
    config_id = fields.Many2one('ycc.branch', required=True, readonly=True)
    date = fields.Date(string='تاريخ الحجز', required=True, default=fields.Date.context_today)
    slot_id = fields.Many2one('ycc.slot', string='بداية الفترة')
    allowed_slot_ids = fields.Many2many('ycc.slot', compute='_compute_day')
    day_capacity = fields.Integer(compute='_compute_day', string='سعة اليوم')
    day_booked = fields.Integer(compute='_compute_day', string='المحجوز')
    day_remaining = fields.Integer(compute='_compute_day', string='المتبقي')
    day_note = fields.Char(compute='_compute_day')
    service_id = fields.Many2one('ycc.service', string='الخدمة')
    is_check_only = fields.Boolean(string='حجز تشييك مستقل (بدون أمر تركيب)')
    note = fields.Text(string='ملاحظات الحجز')

    @api.model
    def default_get(self, field_names):
        res = super().default_get(field_names)
        lead = self.env['ycc.lead'].browse(res.get('lead_id') or self.env.context.get('default_lead_id')).exists()
        if lead:
            res.setdefault('service_id', lead.service_id.id)
            notes = [lead.car_desc and _('السيارة: %s') % lead.car_desc, lead.note]
            res.setdefault('note', '\n'.join(filter(None, notes)) or False)
        return res

    def _closures(self, day):
        Exception_ = self.env['ycc.exception']
        day_s = fields.Date.to_string(day)
        return Exception_.search([('branch_id', '=', self.config_id.id), ('date', '<=', day_s),
                                  '|', '&', ('end_date', '=', False), ('date', '=', day_s), ('end_date', '>=', day_s)])

    @api.depends('date', 'config_id')
    def _compute_day(self):
        Appt = self.env['ycc.appointment']
        for wiz in self:
            wiz.allowed_slot_ids = False
            wiz.day_capacity = wiz.config_id.capacity or 0
            wiz.day_booked = wiz.day_remaining = 0
            wiz.day_note = False
            if not wiz.config_id or not wiz.date:
                continue
            day = fields.Date.from_string(wiz.date)
            today = fields.Date.from_string(fields.Date.context_today(wiz))
            closures = wiz._closures(day)
            if closures.filtered(lambda c: not c.slot_id):
                wiz.day_note = _('الفرع مغلق في هذا اليوم: %s') % (closures.filtered(lambda c: not c.slot_id)[:1].reason or _('إجازة'))
                continue
            slots = self.env['ycc.slot'].search([('branch_id', '=', wiz.config_id.id), ('active', '=', True)])
            slots = slots.filtered(lambda sl: sl.operates_on(day)) - closures.mapped('slot_id')
            if day == today:
                tz = pytz.timezone(self.env.user.tz or 'Asia/Riyadh')
                now = datetime.now(tz)
                hour_now = now.hour + now.minute / 60.0
                slots = slots.filtered(lambda sl: sl.end_hour > hour_now)
            if Appt._ycc_slot_rule_on(wiz.config_id):
                slots -= Appt._ycc_taken_slots(wiz.config_id.id, day)
            wiz.allowed_slot_ids = slots
            booked = len(Appt._daily_occupied_appointments(wiz.config_id.id, wiz.date))
            wiz.day_booked = booked
            wiz.day_remaining = max(0, wiz.day_capacity - booked)
            if day < today:
                wiz.day_note = _('تاريخ سابق — الحجز بتاريخ سابق متاح لمدير المواعيد فقط.')
            elif not slots:
                wiz.day_note = (_('كل الفترات محجوزة في هذا اليوم (كل فترة تستقبل سيارة واحدة) — اختر يومًا آخر.')
                                if Appt._ycc_slot_rule_on(wiz.config_id) else _('لا توجد فترات استقبال متاحة في هذا اليوم.'))
            elif not wiz.day_remaining:
                wiz.day_note = _('اكتملت سعة الفرع في هذا اليوم — اختر يومًا آخر.')

    @api.onchange('date')
    def _onchange_date(self):
        if self.slot_id and self.slot_id not in self.allowed_slot_ids:
            self.slot_id = False

    def action_book(self):
        self.ensure_one()
        lead = self.lead_id
        if not self.env['ycc.appointment']._ycc_can_book():
            raise UserError(_('الحجز يحتاج صلاحية «موظف الحجوزات».'))
        if not self.slot_id:
            raise UserError(_('اختر بداية الفترة.'))
        if self.slot_id not in self.allowed_slot_ids:
            raise UserError(_('الفترة المختارة غير متاحة في هذا اليوم.'))
        if not self.day_remaining:
            raise UserError(_('اكتملت سعة الفرع في هذا اليوم — اختر يومًا آخر.'))
        partner = lead._ensure_partner()
        vals = {
            'partner_id': partner.id, 'phone': lead.phone, 'branch_id': self.config_id.id,
            'date': self.date, 'slot_id': self.slot_id.id, 'is_check_only': self.is_check_only,
            'service_id': self.service_id.id or False, 'notes': self.note or False,
            'vehicle_plate': lead.vehicle_plate or False, 'car_type_id': lead.car_type_id.id or False,
            'agency_id': lead.agency_id.id or False, 'ycc_lead_id': lead.id,
        }
        Appt = self.env['ycc.appointment'].with_context({k: v for k, v in self.env.context.items()
                                                          if not k.startswith('default_') and k != 'ycc_lead_id'})
        booking = Appt.create({k: v for k, v in vals.items() if k in Appt._fields})
        return {'type': 'ir.actions.act_window', 'name': booking.name, 'res_model': 'ycc.appointment',
                'res_id': booking.id, 'view_mode': 'form', 'target': 'current'}


class YCCLeadImportWizard(models.TransientModel):
    _name = 'ycc.lead.import.wizard'
    _description = 'استيراد قائمة عملاء محتملين'

    file = fields.Binary(string='الملف (Excel أو CSV)')
    filename = fields.Char()
    agency_id = fields.Many2one('wo.agency', string='الوكالة / المصدر')
    source_note = fields.Char(string='تفاصيل المصدر')
    custom_branch_id = fields.Many2one('custom.branches', string='الفرع', required=True,
                                       default=lambda self: _default_custom_branch(self.env),
                                       domain=lambda self: [('id', 'in', _allowed_custom_branches(self.env).ids)])
    received_date = fields.Date(string='تاريخ الاستلام', default=fields.Date.context_today, required=True)
    assign_mode = fields.Selection([('me', 'أنا'), ('user', 'موظف محدد'), ('spread', 'توزيع بالتساوي على موظفي الفرع')],
                                   string='إسناد المتابعة إلى', default='me', required=True)
    user_id = fields.Many2one('res.users', string='الموظف')
    skip_duplicates = fields.Boolean(string='تجاهل الأرقام المكررة', default=True,
                                     help='يتجاهل الرقم إذا كان له عميل محتمل مفتوح أو حجز قائم.')
    state = fields.Selection([('upload', 'رفع'), ('done', 'النتيجة')], default='upload')
    result_created = fields.Integer(readonly=True, string='أُضيف')
    result_duplicates = fields.Integer(readonly=True, string='مكرر')
    result_invalid = fields.Integer(readonly=True, string='غير صالح')
    result_details = fields.Text(readonly=True, string='التفاصيل')

    # ------------------------------------------------------------- parsing
    def _rows(self):
        data = base64.b64decode(self.file or b'')
        name = (self.filename or '').lower()
        if name.endswith('.csv') or name.endswith('.txt'):
            text = data.decode('utf-8-sig', errors='replace')
            dialect = csv.Sniffer().sniff(text[:2048], delimiters=',;\t') if text.strip() else csv.excel
            return [list(r) for r in csv.reader(io.StringIO(text), dialect)]
        if name.endswith('.xlsx') or name.endswith('.xls'):
            try:
                import xlrd
                book = xlrd.open_workbook(file_contents=data)
                sheet = book.sheet_by_index(0)
                return [[sheet.cell_value(r, c) for c in range(sheet.ncols)] for r in range(sheet.nrows)]
            except Exception:
                try:
                    import openpyxl
                    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
                    return [list(row) for row in wb.worksheets[0].iter_rows(values_only=True)]
                except Exception:
                    raise UserError(_('تعذر قراءة ملف Excel. احفظه بصيغة CSV (UTF-8) وأعد المحاولة.'))
        raise UserError(_('الصيغ المدعومة: xlsx أو xls أو csv.'))

    @staticmethod
    def _cell(value):
        if value is None:
            return ''
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        return str(value).strip()

    def _columns(self, header):
        mapping = {}
        lowered = [self._cell(h).lower() for h in header]
        for key, aliases in HEADER_ALIASES.items():
            for idx, title in enumerate(lowered):
                if title in [a.lower() for a in aliases]:
                    mapping[key] = idx
                    break
        return mapping

    def _assignees(self):
        if self.assign_mode == 'user':
            if not self.user_id:
                raise UserError(_('اختر الموظف.'))
            return self.user_id
        if self.assign_mode == 'spread':
            group = self.env.ref(LEAD_GROUP)
            users = group.users.filtered(lambda u: u.active and not u.share)
            branch = self.custom_branch_id
            if branch and 'allowed_branch_ids' in users._fields:
                users = users.filtered(lambda u: branch in u.allowed_branch_ids)
            if not users:
                raise UserError(_('لا يوجد موظفون بصلاحية «العملاء المحتملون — متابعة» في هذا الفرع.'))
            return users.sorted('id')
        return self.env.user

    def action_import(self):
        self.ensure_one()
        if not self.env.user.has_group(LEAD_GROUP):
            raise UserError(_('الاستيراد يحتاج صلاحية «العملاء المحتملون — متابعة».'))
        if not self.file:
            raise UserError(_('ارفع الملف أولًا.'))
        rows = [r for r in self._rows() if any(self._cell(c) for c in r)]
        if not rows:
            raise UserError(_('الملف فارغ.'))
        cols = self._columns(rows[0])
        has_header = 'phone' in cols
        if has_header:
            rows = rows[1:]
        else:
            cols = {'name': 0, 'phone': 1, 'car': 2, 'note': 3}
        users = self._assignees()
        Lead = self.env['ycc.lead']
        Appt = self.env['ycc.appointment'].sudo()
        created, dup, invalid, details, seen = 0, 0, 0, [], set()
        line_offset = 2 if has_header else 1
        for index, row in enumerate(rows):
            line = index + line_offset
            get = lambda key: self._cell(row[cols[key]]) if key in cols and cols[key] < len(row) else ''
            phone = normalize_phone(get('phone'))
            name = get('name') or phone
            if not re.fullmatch(r'05[0-9]{8}', phone or ''):
                invalid += 1
                details.append(_('سطر %s: رقم غير صالح «%s»') % (line, get('phone')))
                continue
            if phone in seen or (self.skip_duplicates and (
                    Lead.sudo().search_count([('phone', '=', phone), ('state', 'in', OPEN_STATES)])
                    or Appt.search_count([('phone', '=', phone), ('state', 'in', ('provisional', 'contacting', 'confirmed', 'done', 'postponed'))]))):
                dup += 1
                details.append(_('سطر %s: %s مكرر') % (line, phone))
                continue
            seen.add(phone)
            user = users[created % len(users)]
            Lead.create({
                'name': name, 'phone': phone, 'car_desc': get('car') or False, 'vehicle_plate': get('plate') or False,
                'note': get('note') or False, 'agency_id': self.agency_id.id, 'source_note': self.source_note,
                'custom_branch_id': self.custom_branch_id.id, 'received_date': self.received_date, 'user_id': user.id,
            })
            created += 1
        self.write({'state': 'done', 'result_created': created, 'result_duplicates': dup,
                    'result_invalid': invalid, 'result_details': '\n'.join(details[:200]) or False})
        return {'type': 'ir.actions.act_window', 'res_model': self._name, 'res_id': self.id,
                'view_mode': 'form', 'target': 'new', 'name': _('نتيجة الاستيراد')}

    def action_open_leads(self):
        action = self.env.ref('yousentech_car_appointments.action_ycc_lead_due').read()[0]
        action['context'] = {'search_default_due': 1}
        return action


class YCCAppointmentLead(models.Model):
    _inherit = 'ycc.appointment'

    ycc_lead_id = fields.Many2one('ycc.lead', string='العميل المحتمل', readonly=True, copy=False, index=True)

    @api.model
    def default_get(self, field_names):
        res = super().default_get(field_names)
        lead_id = self.env.context.get('ycc_lead_id')
        if lead_id:
            lead = self.env['ycc.lead'].sudo().browse(lead_id).exists()
            if lead and not (lead.appointment_id and lead.appointment_id.state not in ('cancelled', 'expired', 'no_show')):
                # bookings keep their appointment configuration: pick the one of the lead's branch
                config = self.env['ycc.branch'].search([('branch_id', '=', lead.custom_branch_id.id), ('active', '=', True)], limit=1)
                values = {'ycc_lead_id': lead.id, 'partner_id': lead.partner_id.id, 'phone': lead.phone,
                          'branch_id': config.id, 'vehicle_plate': lead.vehicle_plate,
                          'car_type_id': lead.car_type_id.id, 'agency_id': lead.agency_id.id,
                          'service_id': lead.service_id.id,
                          'notes': '\n'.join(filter(None, [lead.car_desc and _('السيارة: %s') % lead.car_desc, lead.note]))}
                res.update({k: v for k, v in values.items() if k in field_names and v})
        return res

    @api.model
    def create(self, vals):
        lead_id = vals.get('ycc_lead_id') or self.env.context.get('ycc_lead_id')
        lead = self.env['ycc.lead'].sudo().browse(lead_id).exists() if lead_id else False
        if lead and lead.appointment_id and lead.appointment_id.state not in ('cancelled', 'expired', 'no_show'):
            lead = False  # already converted: a second booking from the same screen is not linked again
        if lead:
            vals = dict(vals, ycc_lead_id=lead.id)
        elif 'ycc_lead_id' in vals:
            vals = dict(vals, ycc_lead_id=False)
        rec = super().create(vals)
        if lead:
            lead._mark_booked(rec)
        return rec
