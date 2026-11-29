# -*- coding: utf-8 -*-
from odoo import api, fields, models, _
from datetime import datetime
from odoo.exceptions import UserError


class YCCInstallationOrder(models.Model):
    _inherit = 'wo.installation.order.mst'

    check_date = fields.Date(string='تاريخ موعد التشييك', tracking=True, copy=False, index=True)
    # V6.81: the customer may do the check-up at another branch.
    ycc_check_branch_id = fields.Many2one('custom.branches', string='فرع التشييك', tracking=True, copy=False, index=True,
                                          help='الفرع الذي سيُتم فيه العميل التشييك القادم. يُحسب التشييك ضمن سعة هذا الفرع '
                                               'ويظهر في تقويمه. يُملأ تلقائيًا بفرع الأمر.')
    ycc_check_state = fields.Selection([('scheduled', 'مجدول'), ('arrived', 'وصلت السيارة'), ('done', 'تم التشييك')],
                                       string='حالة التشييك', copy=False, tracking=True)
    ycc_check_arrived_at = fields.Datetime(string='وصول سيارة التشييك', copy=False, readonly=True)
    ycc_check_done_at = fields.Datetime(string='الانتهاء من التشييك', copy=False, readonly=True)
    ycc_check_done_by = fields.Many2one('res.users', string='أنهى التشييك', copy=False, readonly=True)
    ycc_check_date_editable = fields.Boolean(
        string='السماح بتحديد موعد التشييك', compute='_compute_ycc_check_date_editable')

    @api.depends('create_invoice_id', 'create_invoice_id.state')
    def _compute_ycc_check_date_editable(self):
        for order in self:
            order.ycc_check_date_editable = bool(
                order.create_invoice_id and order.create_invoice_id.state == 'posted')

    def _ycc_assert_check_date_editable(self, vals):
        if 'check_date' not in vals and 'ycc_check_branch_id' not in vals:
            return
        for order in self:
            new_date = fields.Date.to_date(vals['check_date']) if vals.get('check_date') else False
            date_changed = 'check_date' in vals and order.check_date != new_date
            branch_changed = 'ycc_check_branch_id' in vals and order.ycc_check_branch_id.id != (vals.get('ycc_check_branch_id') or False)
            if not (date_changed or branch_changed):
                continue
            if not (order.create_invoice_id and order.create_invoice_id.state == 'posted'):
                raise UserError(_('لا يمكن تحديد أو تغيير موعد التشييك أو فرعه قبل ترحيل فاتورة أمر التركيب.'))
            if order.ycc_check_state == 'done':
                raise UserError(_('انتهى تشييك هذه السيارة؛ لا يمكن تغيير موعده أو فرعه.'))

    @api.model
    def _ycc_check_defaults(self, vals, order=None):
        """Fill the check branch with the order branch and reset the check status
        whenever a check-up date is set or moved."""
        vals = dict(vals)
        if 'check_date' in vals or 'ycc_check_branch_id' in vals:
            if vals.get('check_date') or (order and order.check_date and 'check_date' not in vals):
                if not vals.get('ycc_check_branch_id') and not (order and order.ycc_check_branch_id and 'ycc_check_branch_id' not in vals):
                    vals['ycc_check_branch_id'] = vals.get('branch_id') or (order.branch_id.id if order else False)
                vals.update(ycc_check_state='scheduled', ycc_check_arrived_at=False, ycc_check_done_at=False,
                            ycc_check_done_by=False)
            elif 'check_date' in vals and not vals.get('check_date'):
                vals.update(ycc_check_branch_id=False, ycc_check_state=False, ycc_check_arrived_at=False,
                            ycc_check_done_at=False, ycc_check_done_by=False)
        return vals

    def sale_order(self):
        """Block sales order/invoice creation until installation work is complete.

        Keep the core qimamhd_wo_v3 implementation intact: after validating the
        workflow state, delegate all original behavior to super().
        """
        for order in self:
            if order.state not in ('execute_completed', 'complete_work'):
                raise UserError(_('لا يمكن إنشاء أمر البيع أو الفاتورة قبل اكتمال العمل في أمر التركيب.'))
        return super(YCCInstallationOrder, self).sale_order()

    def write(self, vals):
        self._ycc_assert_check_date_editable(vals)
        if ('check_date' in vals or 'ycc_check_branch_id' in vals) and not self.env.context.get('ycc_check_flow'):
            for order in self:
                super(YCCInstallationOrder, order).write(self._ycc_check_defaults(vals, order))
            vals = {k: v for k, v in vals.items() if k not in ('check_date', 'ycc_check_branch_id')}
            if not vals:
                return True
        if 'delivery_date' in vals and any(order.ycc_appointment_id for order in self) and not self.env.context.get('ycc_delivery_change_reason'):
            raise UserError(_('تغيير موعد تسليم أمر مرتبط بحجز يجب أن يتم من زر تغيير موعد التسليم مع تسجيل السبب.'))
        if 'create_invoice_id' in vals and vals.get('create_invoice_id'):
            for order in self:
                if order.state not in ('execute_completed', 'complete_work') and vals.get('state') not in ('execute_completed', 'complete_work'):
                    raise UserError(_('لا يمكن إنشاء أو ربط فاتورة قبل إنجاز العمل في أمر التركيب.'))
        return super(YCCInstallationOrder, self).write(vals)

    # V6.67: header fields are read-only from approval onwards (view rule), so the
    # delivery date changes through this button with a recorded reason.
    YCC_DELIVERY_CHANGE_STATES = ('confirm', 'under_checking', 'work_order', 'execute_request', 'execute_started')

    def action_ycc_open_delivery_change(self):
        self.ensure_one()
        if self.state not in self.YCC_DELIVERY_CHANGE_STATES:
            raise UserError(_('لا يمكن تغيير موعد التسليم في حالة أمر التركيب الحالية.'))
        appt = self.ycc_appointment_id
        if appt and not appt._ycc_can_book():
            raise UserError(_('ليس لديك صلاحية تغيير موعد التسليم.'))
        if not appt:
            self.check_access_rights('write')
            self.check_access_rule('write')
        return {'type': 'ir.actions.act_window', 'name': _('تغيير موعد التسليم'),
                'res_model': 'ycc.delivery.change.wizard', 'view_mode': 'form', 'target': 'new',
                'context': self.env['ycc.delivery.change.wizard']._ycc_clean_context({
                    'default_installation_order_id': self.id,
                    'default_appointment_id': appt.id or False,
                    'default_old_date': self.delivery_date})}

    def unlink(self):
        linked = self.filtered(lambda order: order.ycc_appointment_id)
        appointments = linked.mapped('ycc_appointment_id')
        result = super(YCCInstallationOrder, self).unlink()
        for appointment in appointments.exists():
            appointment.sudo().with_context(ycc_internal_order_unlink=True).write({
                'installation_order_id': False, 'state': 'confirmed'
            })
            appointment.sudo().message_post(body=_('تم حذف أمر التركيب المرتبط؛ أعيدت حالة الحجز إلى مؤكد. '
                                                   'يمكن لمدير المواعيد إرجاعه إلى حجز مبدئي من زر «إرجاع إلى حجز مبدئي».'))
        return result


    @api.model
    def _ycc_check_count(self, custom_branch_id, check_date):
        """Check-ups held by a branch on a day: orders whose check branch is that branch
        (or, for older orders without one, whose own branch is), cancelled orders excluded."""
        self.env.cr.execute("""
            SELECT COUNT(*) FROM wo_installation_order_mst
             WHERE COALESCE(ycc_check_branch_id, branch_id) = %s AND check_date = %s
               AND COALESCE(state, '') != 'cancel_order'""", (custom_branch_id, check_date))
        return self.env.cr.fetchone()[0]

    @api.constrains('check_date', 'branch_id', 'ycc_check_branch_id', 'state')
    def _check_daily_check_capacity(self):
        for order in self:
            if not order.check_date or order.state == 'cancel_order':
                continue
            check_branch = order.ycc_check_branch_id or order.branch_id
            if not check_branch:
                continue
            config = self.env['ycc.branch'].sudo().search([('branch_id', '=', check_branch.id), ('active', '=', True)], limit=1)
            if not config:
                continue
            # V6.81: a real row update (not only an advisory lock). Odoo runs in REPEATABLE READ,
            # so two users saving at the same moment could both count from an old snapshot and
            # overbook the day. Updating the branch row makes the second save fail with a
            # serialization error, which Odoo retries automatically with fresh data.
            self.env.cr.execute('UPDATE ycc_branch SET check_capacity = check_capacity WHERE id = %s', (config.id,))
            count = self._ycc_check_count(check_branch.id, order.check_date)
            if count > config.check_capacity:
                raise UserError(_('اكتملت سعة التشييك ليوم %s في %s (%s سيارات). اختر تاريخًا أو فرعًا آخر.')
                                % (order.check_date, check_branch.display_name, config.check_capacity))

    @api.model
    def _ycc_init_check_branch(self):
        """Upgrade helper: orders that already have a check-up date get their own branch
        as check branch and the «مجدول» status (idempotent)."""
        self.env.cr.execute("""UPDATE wo_installation_order_mst
                                 SET ycc_check_branch_id = branch_id,
                                     ycc_check_state = COALESCE(ycc_check_state, 'scheduled')
                               WHERE check_date IS NOT NULL AND ycc_check_branch_id IS NULL""")
        return True

    # ------------------------------------------------------------ check flow
    def _ycc_check_guard(self):
        Appt = self.env['ycc.appointment']
        if not (Appt._ycc_can_book() or Appt._ycc_arrival_only_user()):
            raise UserError(_('تسجيل التشييك متاح لموظفي الحجوزات ومندوبي المبيعات.'))
        user = self.env.user
        allowed = user.allowed_branch_ids if 'allowed_branch_ids' in user._fields else False
        for order in self.sudo():
            branch = order.ycc_check_branch_id or order.branch_id
            if allowed is not False and branch not in allowed:
                raise UserError(_('التشييك مسجل في %s، وهو ليس من فروعك.') % branch.display_name)
            if not order.check_date:
                raise UserError(_('لا يوجد موعد تشييك لهذا الأمر.'))

    def ycc_check_mark_arrived(self):
        self._ycc_check_guard()
        now = fields.Datetime.now()
        for order in self.sudo():
            if order.ycc_check_state not in (False, 'scheduled'):
                raise UserError(_('سُجل وصول سيارة التشييك مسبقًا.'))
            order.with_context(ycc_check_flow=True).write({'ycc_check_state': 'arrived', 'ycc_check_arrived_at': now})
            order.message_post(body=_('وصلت السيارة للتشييك (%s) — سجّلها %s.')
                               % ((order.ycc_check_branch_id or order.branch_id).display_name, self.env.user.name))
        return True

    def ycc_check_mark_done(self):
        self._ycc_check_guard()
        now = fields.Datetime.now()
        for order in self.sudo():
            if order.ycc_check_state != 'arrived':
                raise UserError(_('سجّل وصول السيارة أولًا قبل إنهاء التشييك.'))
            order.with_context(ycc_check_flow=True).write({'ycc_check_state': 'done', 'ycc_check_done_at': now,
                                                           'ycc_check_done_by': self.env.user.id})
            order.message_post(body=_('تم الانتهاء من التشييك — %s.') % self.env.user.name)
        return True

    ycc_appointment_id = fields.Many2one('ycc.appointment', string='حجز الموعد المصدر',
                                         readonly=True, copy=False, index=True)

    ycc_booking_date = fields.Date(string='تاريخ الحجز المخطط', related='ycc_appointment_id.date', readonly=True)
    ycc_date_difference_notice = fields.Text(string='ملاحظة اختلاف التواريخ', compute='_compute_ycc_date_difference_notice')

    @api.depends('order_date', 'ycc_appointment_id', 'ycc_appointment_id.date')
    def _compute_ycc_date_difference_notice(self):
        for order in self:
            appt = order.ycc_appointment_id
            if not appt or not appt.date or not order.order_date:
                order.ycc_date_difference_notice = False
                continue
            booking = fields.Date.from_string(appt.date)
            request = fields.Date.from_string(order.order_date)
            days = (request - booking).days
            if days > 0:
                order.ycc_date_difference_notice = _('تنبيه: أمر التركيب بعد موعد الحجز بـ %s يوم. تحقق هل تأخرت السيارة أم تأخر تسجيل الأمر. سيُوثّق الفرق في سجل الحجز وأمر التركيب.') % days
            elif days < 0:
                order.ycc_date_difference_notice = _('تنبيه: أمر التركيب قبل موعد الحجز بـ %s يوم. تأكد من موعد الاستقبال. سيُوثّق الفرق في سجل الحجز وأمر التركيب.') % abs(days)
            else:
                order.ycc_date_difference_notice = False

    @api.model
    def create(self, vals):
        vals = self._ycc_check_defaults(vals) if vals.get('check_date') else vals
        if vals.get('create_invoice_id') and vals.get('state') not in ('execute_completed', 'complete_work'):
            raise UserError(_('لا يمكن إنشاء أو ربط فاتورة قبل إنجاز العمل في أمر التركيب.'))
        appt_id = self.env.context.get('ycc_source_appointment_id')
        if not appt_id:
            return super(YCCInstallationOrder, self).create(vals)
        appt = self.env['ycc.appointment'].browse(appt_id).exists()
        if not appt or appt.state != 'done':
            raise UserError(_('يجب تسجيل وصول السيارة أولاً.'))
        # Serialise creation for the same appointment and branch.
        self.env.cr.execute('SELECT id FROM ycc_appointment WHERE id = %s FOR UPDATE', (appt.id,))
        appt.invalidate_cache(['installation_order_id'])
        if appt.installation_order_id:
            raise UserError(_('تم إنشاء أمر تركيب لهذا الحجز بالفعل؛ افتح الأمر الموجود.'))
        branch_id = appt.branch_id.branch_id.id
        if vals.get('branch_id', branch_id) != branch_id:
            raise UserError(_('فرع أمر التركيب يجب أن يطابق فرع الحجز.'))
        # Original qimanhd_wo_v3 default _get_sequence() uses env.user.branch_id,
        # not the order branch, and can reuse an existing seq for another branch.
        # Lock the actual branch row and allocate the next number there.
        self.env.cr.execute('SELECT id FROM custom_branches WHERE id = %s FOR UPDATE', (branch_id,))
        self.env.cr.execute('SELECT COALESCE(MAX(seq), 0) + 1 FROM wo_installation_order_mst WHERE branch_id = %s', (branch_id,))
        # Order request date is the real date of order creation; booking date is
        # kept separately. Never backdate the request to the appointment.
        if not appt.date:
            raise UserError(_('يجب تحديد تاريخ بداية الحجز قبل إنشاء أمر التركيب.'))
        actual_request_date = fields.Date.context_today(self)
        vals = dict(vals, branch_id=branch_id, seq=self.env.cr.fetchone()[0],
                    agency_id=appt.agency_id.id or False,
                    order_date=actual_request_date, ycc_appointment_id=appt.id, state='draft')
        order = super(YCCInstallationOrder, self).create(vals)
        appt.with_context(ycc_source_appointment_id=appt.id).write({'installation_order_id': order.id, 'state': 'installation_created'})
        booking_date = fields.Date.from_string(appt.date)
        request_date = fields.Date.from_string(actual_request_date)
        difference = (request_date - booking_date).days
        if difference > 0:
            explanation = _('أُنشئ أمر التركيب بعد تاريخ الحجز بـ %s يوم. يرجى مراجعة ما إذا كان السبب تأخر وصول السيارة أو تأخر تسجيل الأمر.') % difference
        elif difference < 0:
            explanation = _('أُنشئ أمر التركيب قبل تاريخ الحجز بـ %s يوم؛ يرجى مراجعة موعد الاستقبال.') % abs(difference)
        else:
            explanation = _('تاريخ طلب أمر التركيب مطابق لتاريخ الحجز.')
        audit = _('مرجع تواريخ الحجز/التركيب: الحجز %s؛ تاريخ الحجز المخطط %s؛ تاريخ ووقت الوصول المسجل %s؛ تاريخ طلب أمر التركيب الفعلي %s؛ أنشأه %s. %s') % (
            appt.name, appt.date, appt.actual_arrival_at or _('غير مسجل'),
            actual_request_date, self.env.user.name, explanation)
        appt.message_post(body=audit)
        # Posting the creation audit may internally update mail.thread fields.
        # Keep the sales-arrival user's normal write restriction intact;
        # elevate only the server-side audit posting, preserving its author.
        order.sudo().message_post(body=audit, author_id=self.env.user.partner_id.id)
        if appt.notes:
            order.sudo().message_post(
                body=_('ملاحظات الحجز: %s') % appt.notes,
                author_id=self.env.user.partner_id.id)
        return order

    # No group-based write prohibition on installation orders. The sales-arrival
    # group controls appointment UI actions; native Odoo ACLs and business
    # validations still apply to installation orders.

    def action_ycc_open_full_order(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window', 'name': _('أمر التركيب'),
            'res_model': self._name, 'res_id': self.id,
            'views': [(self.env.ref('qimamhd_wo_v3.wo_installation_order_view').id, 'form')],
            'view_mode': 'form', 'target': 'current',
        }
