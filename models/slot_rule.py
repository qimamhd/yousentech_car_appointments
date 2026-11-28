# -*- coding: utf-8 -*-
"""V6.80 — optional rule: every reception period accepts one car only.

The switch lives on the official branch table (custom.branches). When it is on:
* the booking form (and the lead booking window) lists only the free periods of
  the chosen day — taken, closed and non-working periods disappear;
* saving re-checks it under the branch lock, so two users cannot take the same
  period at the same time;
* the calendar shows a taken period as full and hides «+ حجز مبدئي» on it.
The daily branch capacity keeps applying on top of it.
"""
from odoo import api, fields, models, _
from odoo.exceptions import ValidationError

OCCUPYING_STATES = ['provisional', 'contacting', 'confirmed', 'done', 'installation_created', 'postponed',
                    'inspection_completed']


class YCCCustomBranchSlotRule(models.Model):
    _inherit = 'custom.branches'

    ycc_one_car_per_slot = fields.Boolean(
        string='كل فترة تستقبل سيارة واحدة',
        help='عند التفعيل: تظهر عند الحجز الفترات الشاغرة فقط في اليوم المختار، ولا يُقبل حجز ثانٍ في نفس الفترة. '
             'السعة اليومية للفرع تبقى سارية.')


class YCCAppointmentSlotRule(models.Model):
    _inherit = 'ycc.appointment'

    ycc_one_car_per_slot = fields.Boolean(related='custom_branch_id.ycc_one_car_per_slot', string='فترة لكل سيارة')
    available_slot_ids = fields.Many2many('ycc.slot', compute='_compute_available_slot_ids', string='الفترات المتاحة')

    @api.model
    def _ycc_slot_rule_on(self, config):
        return bool(config and config.branch_id and config.branch_id.ycc_one_car_per_slot)

    @api.model
    def _ycc_taken_slots(self, config_id, day, exclude_id=0):
        """Periods of `day` already held by an occupying booking of this configuration."""
        day_s = fields.Date.to_string(fields.Date.from_string(day))
        taken = self.env['ycc.slot']
        for booking in self._daily_occupied_appointments(config_id, day_s):
            if booking.id == exclude_id:
                continue
            for period_day, slot in booking._covered_periods():
                if fields.Date.to_string(fields.Date.from_string(period_day)) == day_s:
                    taken |= slot
        return taken

    @api.model
    def _ycc_closed_slots(self, config_id, day):
        """(whole day closed?, closed slots) from the branch exceptions."""
        day_s = fields.Date.to_string(fields.Date.from_string(day))
        closures = self.env['ycc.exception'].search([
            ('branch_id', '=', config_id), ('date', '<=', day_s),
            '|', '&', ('end_date', '=', False), ('date', '=', day_s), ('end_date', '>=', day_s)])
        return bool(closures.filtered(lambda c: not c.slot_id)), closures.mapped('slot_id')

    @api.depends('branch_id', 'date', 'custom_branch_id')
    def _compute_available_slot_ids(self):
        Slot = self.env['ycc.slot']
        for rec in self:
            if not rec.branch_id:
                rec.available_slot_ids = Slot
                continue
            slots = Slot.search([('branch_id', '=', rec.branch_id.id), ('active', '=', True)])
            if rec.date and self._ycc_slot_rule_on(rec.branch_id):
                day = fields.Date.from_string(rec.date)
                whole_day, closed = self._ycc_closed_slots(rec.branch_id.id, day)
                if whole_day:
                    slots = Slot
                else:
                    slots = slots.filtered(lambda s: s.operates_on(day)) - closed
                    slots -= self._ycc_taken_slots(rec.branch_id.id, day, exclude_id=rec._origin.id or 0)
            rec.available_slot_ids = slots

    @api.onchange('date', 'branch_id')
    def _onchange_ycc_slot_rule(self):
        if self._ycc_slot_rule_on(self.branch_id):
            if self.slot_id and self.slot_id not in self.available_slot_ids:
                self.slot_id = False
            if self.end_slot_id and self.end_slot_id not in self.available_slot_ids:
                self.end_slot_id = False

    def _check_capacity(self):
        result = super()._check_capacity()
        self._ycc_check_one_car_per_slot()
        return result

    def _ycc_check_one_car_per_slot(self):
        now = fields.Datetime.now()
        for rec in self:
            if not (rec.slot_id and rec.date and self._ycc_slot_rule_on(rec.branch_id)) or not rec._occupies(now):
                continue
            mine = {(fields.Date.to_string(fields.Date.from_string(d)), s.id): s for d, s in rec._covered_periods()}
            if not mine:
                continue
            first, last = rec._booking_dates()
            others = self.search([
                ('branch_id', '=', rec.branch_id.id), ('id', '!=', rec.id),
                ('date', '<=', fields.Date.to_string(last)),
                '|', '&', ('end_date', '=', False), ('date', '>=', fields.Date.to_string(first)),
                ('end_date', '>=', fields.Date.to_string(first)),
                ('state', 'in', OCCUPYING_STATES)])
            for other in others:
                if not (other.slot_id and other.date and other._occupies(now)):
                    continue
                for d, s in other._covered_periods():
                    key = (fields.Date.to_string(fields.Date.from_string(d)), s.id)
                    if key in mine:
                        raise ValidationError(_(
                            'الفترة %s يوم %s محجوزة للحجز %s.\nفي هذا الفرع كل فترة تستقبل سيارة واحدة — اختر فترة شاغرة.')
                            % (s.name, key[0], other.name))
