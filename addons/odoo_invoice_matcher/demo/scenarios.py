"""Fictitious records shared by the demo and the Odoo integration tests."""
from odoo import Command, fields


class Scenario:
    def __init__(self, env, partner=None, currency=None):
        self.env = env
        self.company = env.company
        self.partner = partner or env["res.partner"].create({"name": "Fictitious Supply Co."})
        self.product = env["product.product"].create({
            "name": "Fictitious packing box",
            "type": "consu",
            "is_storable": True,
            "supplier_taxes_id": [Command.clear()],
            "purchase_method": "receive",
        })
        warehouse = env["stock.warehouse"].search([("company_id", "=", self.company.id)], limit=1)
        self.order = env["purchase.order"].create({
            "partner_id": self.partner.id,
            "currency_id": currency.id if currency else self.company.currency_id.id,
            "picking_type_id": warehouse.in_type_id.id,
            "order_line": [Command.create({
                "product_id": self.product.id,
                "product_qty": 10,
                "price_unit": 10,
                "discount": 10,
                "taxes_id": [Command.clear()],
            })],
        })
        self.order.button_confirm()
        self.line = self.order.order_line

    def receive(self, quantity):
        move = self.line.move_ids.filtered(lambda item: item.state not in ("done", "cancel"))
        move.ensure_one()
        move.quantity = quantity
        move.picked = True
        move._action_done()
        return move

    def return_goods(self, original, quantity):
        picking = original.picking_id
        wizard = self.env["stock.return.picking"].with_context(
            active_model="stock.picking", active_id=picking.id, active_ids=picking.ids,
        ).create({"picking_id": picking.id})
        wizard.product_return_moves.quantity = quantity
        returned = wizard.action_create_returns()
        return_move = self.env["stock.picking"].browse(returned["res_id"]).move_ids
        return_move.ensure_one()
        return_move.to_refund = False
        return_move.quantity = quantity
        return_move.picked = True
        return_move._action_done()
        return return_move

    def bill(
        self, quantity, *, linked=True, refund=False, price=10, discount=10, ref=None,
        uom=None, reversal=None, currency=None, date=None, taxes=None, position=None,
    ):
        move = self.env["account.move"].create({
            "move_type": "in_refund" if refund else "in_invoice",
            "partner_id": self.partner.id,
            "invoice_date": date or fields.Date.today(),
            "currency_id": currency.id if currency else self.company.currency_id.id,
            "fiscal_position_id": position.id if position else False,
            "ref": ref,
            "reversed_entry_id": reversal.id if reversal else False,
            "invoice_line_ids": [Command.create({
                "product_id": self.product.id,
                "product_uom_id": (uom or self.product.uom_id).id,
                "purchase_line_id": self.line.id if linked else False,
                "quantity": quantity,
                "price_unit": price,
                "discount": discount,
                "tax_ids": [Command.set(taxes.ids if taxes else [])],
            })],
        })
        move.action_post()
        return move

    def audit(self, bill, name="Test audit", **values):
        audit = self.env["invoice.matcher.audit"].create({
            "name": name, "bill_id": bill.id, **values,
        })
        audit.action_run()
        return audit
