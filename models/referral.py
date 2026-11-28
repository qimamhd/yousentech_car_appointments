# -*- coding: utf-8 -*-
"""V6.75 — Referral program (برنامج الإحالة).

Every rule lives in the configuration screen (ycc.referral.config), nothing is
fixed in code. The mechanism:

1. Issue    — when a booking's invoice is closed, the customer gets a personal
              referral code (and, optionally, a public page link).
2. Share    — the code is sent to the customer (WhatsApp placeholder for now)
              and the customer passes it to a friend.
3. Use      — the friend gives the code when booking; the booking validates it
              (active, not expired, uses left, not the same customer, new
              customers only when configured) and records a pending referral.
4. Benefit  — the installation order shows the friend's benefit; staff apply
              it within their usual discount limits (qimamhd discount rules
              are left untouched).
5. Qualify  — when the friend's invoice is posted and reaches the minimum, the
              referrer earns a reward (% of the friend's invoice or a fixed
              amount, capped), with its own expiry.
6. Redeem   — credit rewards are used on the referrer's next installation
              order; cash rewards are marked paid by the appointment manager.
"""
import logging
import secrets
from datetime import timedelta

from odoo import api, fields, models, _
from odoo.exceptions import UserError, ValidationError

_logger = logging.getLogger(__name__)

CODE_ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'  # no 0/O/1/I confusion
ISSUE_LOOKBACK_DAYS = 30
REFERRAL_GROUP = 'yousentech_car_appointments.group_ycc_referral'
REFERRAL_MANAGER_GROUP = 'yousentech_car_appointments.group_ycc_referral_manager'


def _referral_user(env):
    return env.user.has_group(REFERRAL_GROUP)


def _referral_manager(env):
    return env.user.has_group(REFERRAL_MANAGER_GROUP)


DEFAULT_MESSAGE = ('مرحبًا {customer} 🌟\n'
                   'شكرًا لثقتك بنا. هذا كود {program} الخاص بك: {code}\n'
                   'شاركه مع من تحب ليحصل على {benefit}، وتحصل أنت على {reward} بعد زيارته.\n'
                   '{link}')


class YCCReferralConfig(models.Model):
    _name = 'ycc.referral.config'
    _description = 'تهيئة برنامج الإحالة'
    _rec_name = 'name'

    name = fields.Char(string='اسم البرنامج', required=True, default='سفراء Pro Master')
    company_id = fields.Many2one('res.company', string='الشركة', required=True, default=lambda self: self.env.company)
    program_active = fields.Boolean(string='تفعيل البرنامج', default=False,
                                    help='عند الإيقاف: لا تصدر أكواد جديدة ولا تقبل أكواد في الحجوزات الجديدة. '
                                         'المكافآت المستحقة سابقًا تبقى كما هي.')
    branch_ids = fields.Many2many('custom.branches', 'ycc_referral_config_custom_branch_rel', 'config_id', 'branch_id',
                                  string='الفروع المشمولة', help='اتركه فارغًا ليشمل البرنامج جميع الفروع.')

    # Code
    code_prefix = fields.Char(string='بادئة الكود', default='PM', size=6)
    code_length = fields.Integer(string='طول الجزء العشوائي', default=6)
    code_validity_days = fields.Integer(string='صلاحية الكود (أيام)', default=90,
                                        help='0 = الكود لا ينتهي.')
    max_uses = fields.Integer(string='أقصى عدد استخدامات للكود', default=0, help='0 = بدون حد.')
    delivery_mode = fields.Selection([('code', 'كود فقط'), ('page', 'كود + صفحة ويب يفتحها الصديق')],
                                     string='طريقة المشاركة', default='code', required=True)

    # Friend benefit
    friend_benefit_type = fields.Selection([
        ('percentage', 'نسبة خصم'),
        ('amount', 'مبلغ خصم ثابت'),
        ('free_service', 'خدمة مجانية'),
    ], string='ميزة الصديق', default='percentage', required=True)
    friend_benefit_value = fields.Float(string='قيمة الخصم', default=10.0)
    friend_free_service = fields.Char(string='الخدمة المجانية', help='مثال: تظليل الزجاج الأمامي، أو تنظيف داخلي.')
    friend_new_only = fields.Boolean(string='للعملاء الجدد فقط', default=True,
                                     help='يرفض الكود إذا كان للصديق فاتورة مرحلة سابقة.')
    friend_min_invoice = fields.Float(string='الحد الأدنى لفاتورة الصديق', default=0.0,
                                      help='لا تُستحق مكافأة المُحيل إذا كانت فاتورة الصديق أقل من هذا المبلغ. 0 = بدون حد.')

    # Referrer reward
    reward_type = fields.Selection([
        ('credit', 'رصيد خصم على الزيارة القادمة'),
        ('cash', 'مبلغ نقدي يُصرف للعميل'),
    ], string='مكافأة المُحيل', default='credit', required=True)
    reward_basis = fields.Selection([('percentage', 'نسبة من فاتورة الصديق'), ('amount', 'مبلغ ثابت')],
                                    string='طريقة الحساب', default='percentage', required=True)
    reward_value = fields.Float(string='قيمة المكافأة', default=2.0)
    reward_amount_base = fields.Selection([('untaxed', 'قبل الضريبة'), ('total', 'شامل الضريبة')],
                                          string='تُحسب النسبة من', default='untaxed', required=True)
    reward_cap = fields.Float(string='الحد الأعلى للمكافأة الواحدة', default=0.0, help='0 = بدون حد.')
    reward_validity_days = fields.Integer(string='صلاحية المكافأة (أيام)', default=180, help='0 = لا تنتهي.')

    message_template = fields.Text(
        string='نص رسالة الكود', default=DEFAULT_MESSAGE,
        help='المتغيرات: {customer} {program} {code} {benefit} {reward} {link} {expiry}')

    # Live numbers
    codes_count = fields.Integer(compute='_compute_stats', string='أكواد صادرة')
    referrals_count = fields.Integer(compute='_compute_stats', string='إحالات')
    qualified_count = fields.Integer(compute='_compute_stats', string='إحالات مؤهلة')
    rewards_available = fields.Float(compute='_compute_stats', string='مكافآت متاحة')
    rewards_used = fields.Float(compute='_compute_stats', string='مكافآت مستخدمة / مصروفة')
    benefit_label = fields.Char(compute='_compute_labels', string='ميزة الصديق')
    reward_label = fields.Char(compute='_compute_labels', string='مكافأة المُحيل')

    _sql_constraints = [('ycc_referral_config_company_unique', 'unique(company_id)',
                         'يوجد إعداد واحد لبرنامج الإحالة لكل شركة.')]

    @api.constrains('code_length', 'friend_benefit_value', 'reward_value', 'friend_benefit_type',
                    'reward_basis', 'code_validity_days', 'reward_validity_days', 'max_uses', 'reward_cap')
    def _check_values(self):
        for cfg in self:
            if not 4 <= cfg.code_length <= 12:
                raise ValidationError(_('طول الجزء العشوائي من الكود يجب أن يكون بين 4 و 12.'))
            if cfg.friend_benefit_type == 'percentage' and not 0 < cfg.friend_benefit_value <= 100:
                raise ValidationError(_('نسبة خصم الصديق يجب أن تكون بين 0 و 100.'))
            if cfg.friend_benefit_type == 'amount' and cfg.friend_benefit_value <= 0:
                raise ValidationError(_('مبلغ خصم الصديق يجب أن يكون أكبر من صفر.'))
            if cfg.reward_basis == 'percentage' and not 0 < cfg.reward_value <= 100:
                raise ValidationError(_('نسبة مكافأة المُحيل يجب أن تكون بين 0 و 100.'))
            if cfg.reward_basis == 'amount' and cfg.reward_value <= 0:
                raise ValidationError(_('مبلغ مكافأة المُحيل يجب أن يكون أكبر من صفر.'))
            if min(cfg.code_validity_days, cfg.reward_validity_days, cfg.max_uses) < 0 or cfg.reward_cap < 0:
                raise ValidationError(_('القيم لا تقبل أرقامًا سالبة.'))

    @api.depends('friend_benefit_type', 'friend_benefit_value', 'friend_free_service',
                 'reward_type', 'reward_basis', 'reward_value', 'reward_amount_base')
    def _compute_labels(self):
        for cfg in self:
            cfg.benefit_label = cfg._benefit_text()
            cfg.reward_label = cfg._reward_text()

    def _compute_stats(self):
        Code = self.env['ycc.referral.code'].sudo()
        Ref = self.env['ycc.referral'].sudo()
        Reward = self.env['ycc.referral.reward'].sudo()
        for cfg in self:
            cfg.codes_count = Code.search_count([('company_id', '=', cfg.company_id.id)])
            cfg.referrals_count = Ref.search_count([('company_id', '=', cfg.company_id.id)])
            cfg.qualified_count = Ref.search_count([('company_id', '=', cfg.company_id.id), ('state', '=', 'qualified')])
            cfg.rewards_available = sum(Reward.search([('company_id', '=', cfg.company_id.id), ('state', '=', 'available')]).mapped('amount'))
            cfg.rewards_used = sum(Reward.search([('company_id', '=', cfg.company_id.id), ('state', 'in', ('used', 'paid'))]).mapped('amount'))

    # ------------------------------------------------------------------ texts
    @staticmethod
    def _fmt(value):
        return ('%.2f' % value).rstrip('0').rstrip('.')

    def _benefit_text(self):
        self.ensure_one()
        if self.friend_benefit_type == 'percentage':
            return _('خصم %s%%') % self._fmt(self.friend_benefit_value)
        if self.friend_benefit_type == 'amount':
            return _('خصم %s ريال') % self._fmt(self.friend_benefit_value)
        return _('خدمة مجانية: %s') % (self.friend_free_service or _('حسب العرض'))

    def _reward_text(self):
        self.ensure_one()
        if self.reward_basis == 'percentage':
            amount = _('%s%% من فاتورة صديقك') % self._fmt(self.reward_value)
        else:
            amount = _('%s ريال') % self._fmt(self.reward_value)
        return amount + (_(' رصيدًا لزيارتك القادمة') if self.reward_type == 'credit' else _(' نقدًا'))

    # ---------------------------------------------------------------- helpers
    @api.model
    def _get(self, company=None):
        company = company or self.env.company
        return self.sudo().search([('company_id', '=', company.id)], limit=1)

    @api.model
    def _ycc_open_config(self):
        if not _referral_manager(self.env):
            raise UserError(_('تهيئة برنامج الإحالة تحتاج صلاحية «برنامج الإحالة — إدارة وتهيئة».'))
        cfg = self._get() or self.sudo().create({'company_id': self.env.company.id})
        view = self.env.ref('yousentech_car_appointments.view_ycc_referral_config_form')
        return {'type': 'ir.actions.act_window', 'name': _('تهيئة برنامج الإحالة'), 'res_model': self._name,
                'res_id': cfg.id, 'view_mode': 'form', 'views': [(view.id, 'form')], 'target': 'current'}

    def _covers(self, branch):
        self.ensure_one()
        return self.program_active and (not self.branch_ids or branch in self.branch_ids)

    def _reward_amount(self, invoice):
        self.ensure_one()
        if self.reward_basis == 'amount':
            amount = self.reward_value
        else:
            base = invoice.amount_untaxed if self.reward_amount_base == 'untaxed' else invoice.amount_total
            amount = abs(base) * self.reward_value / 100.0
        if self.reward_cap:
            amount = min(amount, self.reward_cap)
        return round(amount, 2)

    def _new_code(self):
        self.ensure_one()
        Code = self.env['ycc.referral.code'].sudo()
        prefix = (self.code_prefix or '').strip().upper()
        for _attempt in range(20):
            code = prefix + ''.join(secrets.choice(CODE_ALPHABET) for _i in range(self.code_length or 6))
            if not Code.search_count([('name', '=', code)]):
                return code
        raise UserError(_('تعذر توليد كود إحالة فريد؛ زد طول الجزء العشوائي في التهيئة.'))

    def action_view_codes(self):
        return self.env.ref('yousentech_car_appointments.action_ycc_referral_code').read()[0]

    def action_view_referrals(self):
        return self.env.ref('yousentech_car_appointments.action_ycc_referral').read()[0]

    def action_view_rewards(self):
        return self.env.ref('yousentech_car_appointments.action_ycc_referral_reward').read()[0]

    def action_run_now(self):
        """Run the issue / qualify / expire cycle now (same job as the hourly cron)."""
        self.env['ycc.referral.code'].cron_referral_cycle()
        return True


class YCCReferralCode(models.Model):
    _name = 'ycc.referral.code'
    _description = 'كود إحالة'
    _inherit = ['mail.thread']
    _order = 'issued_on desc, id desc'

    name = fields.Char(string='الكود', required=True, readonly=True, index=True, copy=False)
    partner_id = fields.Many2one('res.partner', string='العميل المُحيل', required=True, readonly=True, index=True)
    phone = fields.Char(string='الجوال', readonly=True)
    company_id = fields.Many2one('res.company', string='الشركة', required=True, default=lambda self: self.env.company)
    source_appointment_id = fields.Many2one('ycc.appointment', string='الحجز المصدر', readonly=True)
    custom_branch_id = fields.Many2one(related='source_appointment_id.custom_branch_id', store=True, string='الفرع')
    issued_on = fields.Date(string='تاريخ الإصدار', readonly=True, default=fields.Date.context_today)
    expires_on = fields.Date(string='ينتهي في', readonly=True)
    state = fields.Selection([('active', 'فعّال'), ('disabled', 'موقوف')], default='active', required=True,
                             string='الحالة', tracking=True)
    is_expired = fields.Boolean(compute='_compute_usage', string='منتهي')
    referral_ids = fields.One2many('ycc.referral', 'code_id', string='الإحالات')
    uses_count = fields.Integer(compute='_compute_usage', string='مرات الاستخدام')
    qualified_count = fields.Integer(compute='_compute_usage', string='إحالات مؤهلة')
    balance = fields.Float(compute='_compute_usage', string='رصيد المكافآت المتاح')
    share_url = fields.Char(compute='_compute_share_url', string='رابط المشاركة')
    last_sent_at = fields.Datetime(string='آخر إرسال', readonly=True)

    _sql_constraints = [('ycc_referral_code_unique', 'unique(name)', 'كود الإحالة مستخدم من قبل.')]

    def _compute_usage(self):
        today = fields.Date.context_today(self)
        Reward = self.env['ycc.referral.reward'].sudo()
        for rec in self:
            active_refs = rec.referral_ids.filtered(lambda r: r.state != 'cancelled')
            rec.uses_count = len(active_refs)
            rec.qualified_count = len(active_refs.filtered(lambda r: r.state == 'qualified'))
            rec.is_expired = bool(rec.expires_on and rec.expires_on < today)
            rec.balance = sum(Reward.search([('partner_id', '=', rec.partner_id.id), ('state', '=', 'available')]).mapped('amount'))

    def _compute_share_url(self):
        base = self.env['ir.config_parameter'].sudo().get_param('web.base.url', '')
        for rec in self:
            cfg = self.env['ycc.referral.config']._get(rec.company_id)
            rec.share_url = '%s/ycc/referral/%s' % (base, rec.name) if cfg and cfg.delivery_mode == 'page' else False

    def _usable_error(self, cfg):
        """Return the reason this code cannot be used now, or False."""
        self.ensure_one()
        if self.state != 'active':
            return _('كود الإحالة %s موقوف.') % self.name
        if self.is_expired:
            return _('انتهت صلاحية كود الإحالة %s بتاريخ %s.') % (self.name, self.expires_on)
        if cfg.max_uses and self.uses_count >= cfg.max_uses:
            return _('استُخدم كود الإحالة %s الحد الأقصى من المرات (%s).') % (self.name, cfg.max_uses)
        return False

    def _message(self):
        self.ensure_one()
        cfg = self.env['ycc.referral.config']._get(self.company_id)
        values = {'customer': self.partner_id.name or '', 'program': cfg.name if cfg else '',
                  'code': self.name, 'benefit': cfg._benefit_text() if cfg else '',
                  'reward': cfg._reward_text() if cfg else '', 'link': self.share_url or '',
                  'expiry': fields.Date.to_string(self.expires_on) if self.expires_on else ''}
        template = (cfg.message_template if cfg else '') or DEFAULT_MESSAGE
        try:
            return template.format(**values).strip()
        except (KeyError, IndexError, ValueError):
            return DEFAULT_MESSAGE.format(**values).strip()

    def _send(self):
        """WhatsApp is not configured yet: print the prepared message (placeholder)."""
        for rec in self:
            message = rec._message()
            # TODO(WhatsApp): replace with the WhatsApp gateway call once configured.
            print('[YCC WhatsApp placeholder] referral code to=%s\n%s' % (rec.phone or '', message))
            _logger.info('YCC referral code %s prepared for %s (WhatsApp not configured)', rec.name, rec.phone or '')
            rec.sudo().write({'last_sent_at': fields.Datetime.now()})
            rec.sudo().message_post(body=_('جُهزت رسالة الكود للعميل (الإرسال الفعلي عبر واتساب قيد الإعداد):<br/>%s')
                                    % message.replace('\n', '<br/>'))

    def action_send(self):
        if not _referral_user(self.env):
            raise UserError(_('إرسال كود الإحالة يحتاج صلاحية «برنامج الإحالة — استخدام».'))
        self._send()
        return True

    def action_disable(self):
        self._manager_only()
        self.write({'state': 'disabled'})

    def action_enable(self):
        self._manager_only()
        self.write({'state': 'active'})

    def _manager_only(self):
        if not _referral_manager(self.env):
            raise UserError(_('هذا الإجراء يحتاج صلاحية «برنامج الإحالة — إدارة وتهيئة».'))

    # --------------------------------------------------------------- the cycle
    @api.model
    def _issue_for(self, appointment, cfg):
        partner = appointment.partner_id
        if not partner:
            return self.browse()
        existing = self.sudo().search([('partner_id', '=', partner.id), ('company_id', '=', cfg.company_id.id),
                                       ('state', '=', 'active')], limit=1)
        if existing and not existing.is_expired:
            return self.browse()
        today = fields.Date.context_today(self)
        code = self.sudo().create({
            'name': cfg._new_code(), 'partner_id': partner.id, 'company_id': cfg.company_id.id,
            'phone': appointment.phone or partner.mobile or partner.phone or '',
            'source_appointment_id': appointment.id, 'issued_on': today,
            'expires_on': today + timedelta(days=cfg.code_validity_days) if cfg.code_validity_days else False,
        })
        appointment.sudo().message_post(body=_('أُصدر كود إحالة للعميل ضمن %s: <b>%s</b>') % (cfg.name, code.name))
        return code

    @api.model
    def cron_referral_cycle(self):
        Appt = self.env['ycc.appointment'].sudo()
        Feedback = self.env['ycc.feedback']
        today = fields.Date.context_today(self)
        # 1) issue codes for recently closed invoices
        issued = self.browse()
        for cfg in self.env['ycc.referral.config'].sudo().search([('program_active', '=', True)]):
            domain = [('installation_order_id', '!=', False), ('is_check_only', '=', False),
                      ('company_id', '=', cfg.company_id.id)] if 'company_id' in Appt._fields else \
                     [('installation_order_id', '!=', False), ('is_check_only', '=', False)]
            if cfg.branch_ids:
                domain.append(('custom_branch_id', 'in', cfg.branch_ids.ids))
            for appt in Appt.search(domain):
                invoice = Feedback._invoice_of(appt)
                if not invoice:
                    continue
                if (today - Feedback._invoice_day(invoice)).days > ISSUE_LOOKBACK_DAYS:
                    continue
                issued |= self._issue_for(appt, cfg)
        issued._send()
        # 2) qualify / cancel pending referrals
        self.env['ycc.referral'].sudo().search([('state', '=', 'pending')])._ycc_evaluate()
        # 3) expire rewards
        self.env['ycc.referral.reward'].sudo().search(
            [('state', '=', 'available'), ('expires_on', '!=', False), ('expires_on', '<', today)]
        ).write({'state': 'expired'})
        return len(issued)


class YCCReferral(models.Model):
    _name = 'ycc.referral'
    _description = 'إحالة'
    _inherit = ['mail.thread']
    _order = 'create_date desc, id desc'

    name = fields.Char(compute='_compute_name', store=True, string='المرجع')
    code_id = fields.Many2one('ycc.referral.code', string='كود الإحالة', required=True, readonly=True, ondelete='restrict', index=True)
    company_id = fields.Many2one(related='code_id.company_id', store=True, string='الشركة')
    referrer_id = fields.Many2one(related='code_id.partner_id', store=True, string='العميل المُحيل')
    appointment_id = fields.Many2one('ycc.appointment', string='حجز الصديق', required=True, readonly=True, ondelete='cascade', index=True)
    friend_partner_id = fields.Many2one(related='appointment_id.partner_id', store=True, string='الصديق')
    custom_branch_id = fields.Many2one(related='appointment_id.custom_branch_id', store=True, string='الفرع')
    installation_order_id = fields.Many2one(related='appointment_id.installation_order_id', string='أمر التركيب')
    benefit_label = fields.Char(string='ميزة الصديق', readonly=True)
    state = fields.Selection([
        ('pending', 'بانتظار إقفال فاتورة الصديق'),
        ('qualified', 'مؤهلة — أضيفت المكافأة'),
        ('rejected', 'غير مؤهلة'),
        ('cancelled', 'ملغاة'),
    ], default='pending', required=True, string='الحالة', tracking=True, index=True)
    friend_invoice_id = fields.Many2one('account.move', string='فاتورة الصديق', readonly=True)
    friend_invoice_amount = fields.Float(string='مبلغ فاتورة الصديق', readonly=True)
    reward_id = fields.Many2one('ycc.referral.reward', string='المكافأة', readonly=True)
    reward_amount = fields.Float(related='reward_id.amount', string='قيمة المكافأة')
    reject_reason = fields.Char(string='السبب', readonly=True)

    _sql_constraints = [('ycc_referral_booking_unique', 'unique(appointment_id)', 'الحجز مرتبط بإحالة بالفعل.')]

    @api.depends('code_id.name', 'appointment_id.name')
    def _compute_name(self):
        for rec in self:
            rec.name = '%s ← %s' % (rec.code_id.name or '', rec.appointment_id.name or '')

    def _ycc_evaluate(self):
        Feedback = self.env['ycc.feedback']
        Reward = self.env['ycc.referral.reward'].sudo()
        today = fields.Date.context_today(self)
        for rec in self.filtered(lambda r: r.state == 'pending'):
            appt = rec.appointment_id
            order = appt.installation_order_id
            if appt.state in ('cancelled', 'no_show', 'expired') or (order and order.state == 'cancel_order'):
                rec.write({'state': 'cancelled', 'reject_reason': _('أُلغي حجز الصديق أو أمر التركيب.')})
                continue
            invoice = Feedback._invoice_of(appt) if order else False
            if not invoice:
                continue
            cfg = self.env['ycc.referral.config']._get(rec.company_id)
            if not cfg:
                continue
            base = invoice.amount_untaxed if cfg.reward_amount_base == 'untaxed' else invoice.amount_total
            vals = {'friend_invoice_id': invoice.id, 'friend_invoice_amount': abs(base)}
            if cfg.friend_min_invoice and abs(base) < cfg.friend_min_invoice:
                vals.update(state='rejected', reject_reason=_('فاتورة الصديق أقل من الحد الأدنى (%s).') % cfg.friend_min_invoice)
                rec.write(vals)
                continue
            amount = cfg._reward_amount(invoice)
            reward = Reward.create({
                'partner_id': rec.referrer_id.id, 'referral_id': rec.id, 'company_id': rec.company_id.id,
                'amount': amount, 'reward_type': cfg.reward_type,
                'expires_on': today + timedelta(days=cfg.reward_validity_days) if cfg.reward_validity_days else False,
            })
            vals.update(state='qualified', reward_id=reward.id)
            rec.write(vals)
            rec.code_id.message_post(body=_('إحالة مؤهلة: %s — أضيفت مكافأة %s ريال (%s).')
                                     % (rec.friend_partner_id.name or '', amount, dict(reward._fields['reward_type'].selection)[cfg.reward_type]))
            appt.message_post(body=_('أُقفلت فاتورة الصديق؛ استُحقت مكافأة الإحالة للعميل %s.') % (rec.referrer_id.name or ''))

    def action_cancel(self):
        if not _referral_manager(self.env):
            raise UserError(_('إلغاء الإحالة يحتاج صلاحية «برنامج الإحالة — إدارة وتهيئة».'))
        for rec in self:
            if rec.state != 'pending':
                raise UserError(_('يمكن إلغاء الإحالة قبل تأهيلها فقط.'))
            rec.write({'state': 'cancelled', 'reject_reason': _('ألغاها %s') % self.env.user.name})


class YCCReferralReward(models.Model):
    _name = 'ycc.referral.reward'
    _description = 'مكافأة إحالة'
    _inherit = ['mail.thread']
    _order = 'create_date desc, id desc'

    partner_id = fields.Many2one('res.partner', string='العميل المُحيل', required=True, readonly=True, index=True)
    company_id = fields.Many2one('res.company', string='الشركة', required=True, readonly=True, default=lambda self: self.env.company)
    referral_id = fields.Many2one('ycc.referral', string='الإحالة', readonly=True, ondelete='restrict')
    friend_partner_id = fields.Many2one(related='referral_id.friend_partner_id', string='الصديق')
    amount = fields.Float(string='المبلغ', readonly=True)
    reward_type = fields.Selection([('credit', 'رصيد خصم'), ('cash', 'نقدي')], string='النوع', readonly=True, required=True)
    state = fields.Selection([
        ('available', 'متاح'), ('used', 'مستخدم على أمر تركيب'), ('paid', 'مصروف نقدًا'), ('expired', 'منتهي'),
    ], default='available', required=True, string='الحالة', tracking=True, index=True)
    expires_on = fields.Date(string='ينتهي في', readonly=True)
    used_order_id = fields.Many2one('wo.installation.order.mst', string='استُخدم على أمر التركيب', readonly=True)
    used_at = fields.Datetime(string='وقت الاستخدام / الصرف', readonly=True)
    used_by = fields.Many2one('res.users', string='بواسطة', readonly=True)

    def action_mark_paid(self):
        if not _referral_manager(self.env):
            raise UserError(_('تسجيل صرف المكافأة يحتاج صلاحية «برنامج الإحالة — إدارة وتهيئة».'))
        for rec in self:
            if rec.state != 'available' or rec.reward_type != 'cash':
                raise UserError(_('يمكن تسجيل الصرف للمكافآت النقدية المتاحة فقط.'))
        self.write({'state': 'paid', 'used_at': fields.Datetime.now(), 'used_by': self.env.user.id})


class YCCAppointmentReferral(models.Model):
    _inherit = 'ycc.appointment'

    referral_code = fields.Char(string='كود الإحالة', copy=False, tracking=True,
                                help='إذا جاء العميل بكود من عميل سابق، أدخله هنا لتسجيل الإحالة وميزة الخصم.')
    referral_ids = fields.One2many('ycc.referral', 'appointment_id', string='الإحالات')
    referral_id = fields.Many2one('ycc.referral', compute='_compute_referral', string='الإحالة')
    referral_state = fields.Selection(related='referral_id.state', string='حالة الإحالة')
    referral_benefit = fields.Char(related='referral_id.benefit_label', string='ميزة الإحالة')
    referral_referrer_id = fields.Many2one(related='referral_id.referrer_id', string='العميل المُحيل')
    partner_referral_code_id = fields.Many2one('ycc.referral.code', compute='_compute_partner_referral', string='كود العميل')
    partner_referral_balance = fields.Float(compute='_compute_partner_referral', string='رصيد مكافآت الإحالة')

    @api.depends('referral_ids', 'referral_ids.state')
    def _compute_referral(self):
        for rec in self:
            rec.referral_id = rec.referral_ids.filtered(lambda r: r.state != 'cancelled')[:1]

    @api.depends('partner_id')
    def _compute_partner_referral(self):
        Code = self.env['ycc.referral.code'].sudo()
        Reward = self.env['ycc.referral.reward'].sudo()
        for rec in self:
            if not rec.partner_id:
                rec.partner_referral_code_id = False
                rec.partner_referral_balance = 0.0
                continue
            rec.partner_referral_code_id = Code.search([('partner_id', '=', rec.partner_id.id), ('state', '=', 'active')], limit=1)
            rec.partner_referral_balance = sum(Reward.search([
                ('partner_id', '=', rec.partner_id.id), ('state', '=', 'available'), ('reward_type', '=', 'credit')]).mapped('amount'))

    @api.model
    def _ycc_norm_code(self, code):
        return (code or '').strip().upper().replace(' ', '') or False

    def _ycc_sync_referral(self):
        """Validate the entered code and keep exactly one live referral per booking."""
        Code = self.env['ycc.referral.code'].sudo()
        Referral = self.env['ycc.referral'].sudo()
        for rec in self:
            code_text = rec._ycc_norm_code(rec.referral_code)
            live = rec.referral_ids.sudo().filtered(lambda r: r.state != 'cancelled')
            if live and live.code_id.name == code_text:
                continue
            if live:
                if live.state != 'pending':
                    raise UserError(_('لا يمكن تغيير كود الإحالة بعد تأهيل الإحالة.'))
                live.write({'state': 'cancelled', 'reject_reason': _('تغيّر كود الإحالة في الحجز.')})
            if not code_text:
                continue
            if not _referral_user(self.env):
                raise UserError(_('إدخال كود الإحالة يحتاج صلاحية «برنامج الإحالة — استخدام».'))
            cfg = self.env['ycc.referral.config']._get(rec.company_id if 'company_id' in rec._fields and rec.company_id else None)
            if not cfg or not cfg._covers(rec.custom_branch_id):
                raise UserError(_('برنامج الإحالة غير مفعّل لهذا الفرع.'))
            code = Code.search([('name', '=', code_text)], limit=1)
            if not code or code.company_id != cfg.company_id:
                raise UserError(_('كود الإحالة %s غير صحيح.') % code_text)
            error = code._usable_error(cfg)
            if error:
                raise UserError(error)
            if code.partner_id == rec.partner_id or (code.phone and rec.phone and code.phone == rec.phone):
                raise UserError(_('لا يمكن للعميل استخدام كود الإحالة الخاص به.'))
            if cfg.friend_new_only and rec._ycc_partner_has_invoice():
                raise UserError(_('كود الإحالة للعملاء الجدد فقط، ولهذا العميل فاتورة سابقة.'))
            Referral.create({'code_id': code.id, 'appointment_id': rec.id, 'benefit_label': cfg._benefit_text()})
            rec.message_post(body=_('سُجلت إحالة بكود %s من العميل %s — ميزة الصديق: %s.')
                             % (code.name, code.partner_id.name or '', cfg._benefit_text()))

    def _ycc_partner_has_invoice(self):
        self.ensure_one()
        Order = self.env['wo.installation.order.mst'].sudo()
        if 'create_invoice_id' not in Order._fields or not self.partner_id:
            return False
        return bool(Order.search_count([('partner_id', '=', self.partner_id.id),
                                        ('create_invoice_id.state', '=', 'posted')]))

    @api.model
    def create(self, vals):
        if vals.get('referral_code'):
            vals = dict(vals, referral_code=self._ycc_norm_code(vals['referral_code']))
        rec = super().create(vals)
        if rec.referral_code:
            rec._ycc_sync_referral()
        return rec

    def write(self, vals):
        if 'referral_code' in vals:
            vals = dict(vals, referral_code=self._ycc_norm_code(vals['referral_code']))
        result = super().write(vals)
        if 'referral_code' in vals or 'partner_id' in vals:
            self._ycc_sync_referral()
        return result

    def action_send_referral_code(self):
        self.ensure_one()
        if not self.partner_referral_code_id:
            raise UserError(_('لا يوجد كود إحالة فعّال لهذا العميل بعد؛ يصدر تلقائيًا بعد إقفال فاتورته.'))
        return self.partner_referral_code_id.action_send()


class YCCInstallationOrderReferral(models.Model):
    _inherit = 'wo.installation.order.mst'

    ycc_referral_benefit = fields.Char(compute='_compute_ycc_referral', string='ميزة الإحالة للعميل')
    ycc_referral_code = fields.Char(compute='_compute_ycc_referral', string='كود الإحالة')
    ycc_referral_balance = fields.Float(compute='_compute_ycc_referral', string='رصيد مكافآت الإحالة المتاح')
    ycc_referral_used = fields.Float(compute='_compute_ycc_referral', string='رصيد إحالة مستخدم على الأمر')

    def _compute_ycc_referral(self):
        Reward = self.env['ycc.referral.reward'].sudo()
        for order in self:
            appt = order.ycc_appointment_id.sudo()
            referral = appt.referral_id if appt else False
            live = referral and referral.state in ('pending', 'qualified')
            order.ycc_referral_benefit = referral.benefit_label if live else False
            order.ycc_referral_code = referral.code_id.name if live else False
            partner = order.partner_id
            order.ycc_referral_balance = sum(Reward.search([
                ('partner_id', '=', partner.id), ('state', '=', 'available'), ('reward_type', '=', 'credit')]).mapped('amount')) if partner else 0.0
            order.ycc_referral_used = sum(Reward.search([('used_order_id', '=', order.id), ('state', '=', 'used')]).mapped('amount')) if order.id else 0.0

    def action_ycc_use_referral_rewards(self):
        self.ensure_one()
        if not _referral_user(self.env):
            raise UserError(_('استخدام رصيد الإحالة يحتاج صلاحية «برنامج الإحالة — استخدام».'))
        if self.state == 'cancel_order':
            raise UserError(_('أمر التركيب ملغي.'))
        invoice = self.create_invoice_id if 'create_invoice_id' in self._fields else False
        if invoice and invoice.state == 'posted':
            raise UserError(_('فاتورة الأمر مرحلة؛ لا يمكن استخدام الرصيد عليه.'))
        rewards = self.env['ycc.referral.reward'].sudo().search([
            ('partner_id', '=', self.partner_id.id), ('state', '=', 'available'), ('reward_type', '=', 'credit')])
        if not rewards:
            raise UserError(_('لا يوجد رصيد إحالة متاح لهذا العميل.'))
        total = sum(rewards.mapped('amount'))
        rewards.write({'state': 'used', 'used_order_id': self.id, 'used_at': fields.Datetime.now(), 'used_by': self.env.user.id})
        self.sudo().message_post(body=_('استُخدم رصيد مكافآت الإحالة للعميل: <b>%s ريال</b>. '
                                        'طبّق المبلغ خصمًا في بنود الأمر.') % total)
        return True

    def action_ycc_release_referral_rewards(self):
        self.ensure_one()
        if not _referral_manager(self.env):
            raise UserError(_('إرجاع رصيد الإحالة يحتاج صلاحية «برنامج الإحالة — إدارة وتهيئة».'))
        rewards = self.env['ycc.referral.reward'].sudo().search([('used_order_id', '=', self.id), ('state', '=', 'used')])
        if not rewards:
            raise UserError(_('لا يوجد رصيد إحالة مستخدم على هذا الأمر.'))
        rewards.write({'state': 'available', 'used_order_id': False, 'used_at': False, 'used_by': False})
        self.sudo().message_post(body=_('أُرجع رصيد الإحالة (%s ريال) إلى العميل بواسطة %s.') % (sum(rewards.mapped('amount')), self.env.user.name))
        return True
