"""
app/services/email_service.py
─────────────────────────────
Transactional HTML email sender using Python's built-in `smtplib` and
`email.mime` modules, configured via `app.config.settings`.
"""

from __future__ import annotations

import html
import logging
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr

from app.config import settings

logger = logging.getLogger(__name__)


def _build_inquiry_html(
    *,
    inquiry_id: int,
    customer_name: str,
    customer_email: str,
    customer_phone: str | None,
    company_boutique: str | None,
    shipping_address: str,
    message: str | None,
    referral_code_used: str | None,
    referrer_label: str | None,
    discount_applied_percent: float,
    total_inr: int,
    items: list[dict],
) -> str:
    esc = html.escape

    item_rows_html = ""
    for item in items:
        qty = int(item["quantity"])
        unit_price = int(item["unit_price_inr"])
        line_total = unit_price * qty
        price_str = f"₹{unit_price:,}" if unit_price > 0 else "Price on Request"
        subtotal_str = f"₹{line_total:,}" if unit_price > 0 else "Price on Request"
        sku_str = esc(item.get("product_sku") or "—")
        item_rows_html += f"""
        <tr>
          <td style="padding:10px 12px;border-bottom:1px solid #e6dfd5;font-size:13px;color:#1F1918;">
            <strong>{esc(item['product_title'])}</strong><br/>
            <span style="font-size:11px;color:#6D6360;">{esc(item['product_category'])} · SKU: {sku_str}</span>
          </td>
          <td style="padding:10px 12px;border-bottom:1px solid #e6dfd5;font-size:13px;text-align:center;color:#1F1918;">
            {qty}
          </td>
          <td style="padding:10px 12px;border-bottom:1px solid #e6dfd5;font-size:13px;text-align:right;color:#1F1918;">
            {price_str}
          </td>
          <td style="padding:10px 12px;border-bottom:1px solid #e6dfd5;font-size:13px;text-align:right;font-weight:600;color:#5B1D43;">
            {subtotal_str}
          </td>
        </tr>
        """

    referral_block = ""
    if referral_code_used:
        referral_block = f"""
        <div style="margin:16px 0;padding:12px 16px;background:#F3EDE5;border-left:3px solid #C69F63;border-radius:6px;font-size:13px;">
          <strong>Referral Code Applied:</strong> {esc(referral_code_used)}
          {f" ({esc(referrer_label)})" if referrer_label else ""}<br/>
          <strong>Discount Applied:</strong> {discount_applied_percent:.2f}%
        </div>
        """
    elif discount_applied_percent > 0:
        referral_block = f"""
        <div style="margin:16px 0;padding:12px 16px;background:#F3EDE5;border-left:3px solid #C69F63;border-radius:6px;font-size:13px;">
          <strong>Role Discount Applied:</strong> {discount_applied_percent:.2f}%
        </div>
        """

    message_block = ""
    if message and message.strip():
        message_block = f"""
        <div style="margin:16px 0;padding:12px 16px;background:#FCF9F5;border:1px solid #e6dfd5;border-radius:6px;font-size:13px;">
          <strong style="color:#5B1D43;">Customer Message:</strong><br/>
          <p style="margin:6px 0 0;color:#1F1918;white-space:pre-wrap;">{esc(message)}</p>
        </div>
        """

    total_str = f"₹{total_inr:,}" if total_inr > 0 else "Price on Request"

    return f"""
    <!DOCTYPE html>
    <html>
    <body style="margin:0;padding:0;background:#FCF9F5;font-family:Arial,Helvetica,sans-serif;color:#1F1918;">
      <div style="max-width:640px;margin:24px auto;background:#ffffff;border:1px solid #e6dfd5;border-radius:12px;overflow:hidden;">
        <div style="background:#5B1D43;padding:24px 28px;color:#FCF9F5;">
          <p style="margin:0 0 4px;font-size:11px;letter-spacing:2px;text-transform:uppercase;color:#DFC08B;">
            Rtech Tesora · Milor Milano India
          </p>
          <h1 style="margin:0;font-size:22px;font-weight:600;">
            New Order Inquiry #{inquiry_id}
          </h1>
        </div>

        <div style="padding:24px 28px;">
          <h2 style="margin:0 0 10px;font-size:14px;text-transform:uppercase;letter-spacing:1px;color:#5B1D43;">
            Customer &amp; Shipping Details
          </h2>
          <table style="width:100%;border-collapse:collapse;font-size:13px;margin-bottom:18px;">
            <tr>
              <td style="padding:4px 0;color:#6D6360;width:140px;">Name:</td>
              <td style="padding:4px 0;"><strong>{esc(customer_name)}</strong></td>
            </tr>
            <tr>
              <td style="padding:4px 0;color:#6D6360;">Email:</td>
              <td style="padding:4px 0;">{esc(customer_email)}</td>
            </tr>
            <tr>
              <td style="padding:4px 0;color:#6D6360;">Phone:</td>
              <td style="padding:4px 0;">{esc(customer_phone or "—")}</td>
            </tr>
            <tr>
              <td style="padding:4px 0;color:#6D6360;">Company / Boutique:</td>
              <td style="padding:4px 0;">{esc(company_boutique or "—")}</td>
            </tr>
            <tr>
              <td style="padding:4px 0;color:#6D6360;vertical-align:top;">Shipping Address:</td>
              <td style="padding:4px 0;">{esc(shipping_address or "—")}</td>
            </tr>
          </table>

          {referral_block}
          {message_block}

          <h2 style="margin:20px 0 10px;font-size:14px;text-transform:uppercase;letter-spacing:1px;color:#5B1D43;">
            Inquiry Items
          </h2>
          <table style="width:100%;border-collapse:collapse;border:1px solid #e6dfd5;">
            <thead>
              <tr style="background:#F3EDE5;">
                <th style="padding:10px 12px;text-align:left;font-size:11px;text-transform:uppercase;color:#6D6360;">Product</th>
                <th style="padding:10px 12px;text-align:center;font-size:11px;text-transform:uppercase;color:#6D6360;">Qty</th>
                <th style="padding:10px 12px;text-align:right;font-size:11px;text-transform:uppercase;color:#6D6360;">Unit Price</th>
                <th style="padding:10px 12px;text-align:right;font-size:11px;text-transform:uppercase;color:#6D6360;">Subtotal</th>
              </tr>
            </thead>
            <tbody>
              {item_rows_html}
            </tbody>
            <tfoot>
              <tr style="background:#FCF9F5;">
                <td colspan="3" style="padding:12px;text-align:right;font-size:14px;font-weight:600;">
                  Estimated Total:
                </td>
                <td style="padding:12px;text-align:right;font-size:16px;font-weight:700;color:#5B1D43;">
                  {total_str}
                </td>
              </tr>
            </tfoot>
          </table>
        </div>

        <div style="background:#421230;padding:14px 28px;color:#E3CFD3;font-size:11px;text-align:center;">
          Rtech Tesora · Official Indian Distributor of Milor S.p.A.
        </div>
      </div>
    </body>
    </html>
    """


def send_order_inquiry_email(
    *,
    inquiry_id: int,
    customer_name: str,
    customer_email: str,
    customer_phone: str | None,
    company_boutique: str | None,
    shipping_address: str,
    message: str | None,
    referral_code_used: str | None,
    referrer_label: str | None,
    discount_applied_percent: float,
    total_inr: int,
    items: list[dict],
    cc_emails: list[str] | None = None,
) -> None:
    """
    Send an HTML order inquiry email to Org B (`settings.ORDER_INQUIRY_TO_EMAIL`),
    CC'ing any referred Agent and their parent Super Agent.

    Designed to run inside FastAPI BackgroundTasks; logs errors rather than
    raising unhandled exceptions.
    """
    to_email = settings.ORDER_INQUIRY_TO_EMAIL.strip() or settings.SMTP_USER
    deduped_cc: list[str] = []
    seen = {to_email.lower()}
    for addr in cc_emails or []:
        clean = addr.strip()
        if clean and clean.lower() not in seen:
            seen.add(clean.lower())
            deduped_cc.append(clean)

    html_body = _build_inquiry_html(
        inquiry_id=inquiry_id,
        customer_name=customer_name,
        customer_email=customer_email,
        customer_phone=customer_phone,
        company_boutique=company_boutique,
        shipping_address=shipping_address,
        message=message,
        referral_code_used=referral_code_used,
        referrer_label=referrer_label,
        discount_applied_percent=discount_applied_percent,
        total_inr=total_inr,
        items=items,
    )

    msg = MIMEMultipart("alternative")
    msg["Subject"] = f"[Rtech Tesora] New Order Inquiry #{inquiry_id} — {customer_name}"
    msg["From"] = formataddr((settings.SMTP_FROM_NAME, settings.SMTP_USER))
    msg["To"] = to_email
    if deduped_cc:
        msg["Cc"] = ", ".join(deduped_cc)
    msg["Reply-To"] = customer_email

    plain_fallback = (
        f"New Order Inquiry #{inquiry_id}\n"
        f"Customer: {customer_name} ({customer_email})\n"
        f"Total INR: {total_inr}\n"
        f"Items: {len(items)}\n"
    )
    msg.attach(MIMEText(plain_fallback, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    if not settings.SMTP_PASSWORD or settings.SMTP_PASSWORD == "your-smtp-password-here":
        logger.warning(
            "SMTP_PASSWORD is not configured; skipping email send for inquiry #%s "
            "(To: %s, CC: %s).",
            inquiry_id,
            to_email,
            deduped_cc,
        )
        return

    recipients = [to_email, *deduped_cc]
    try:
        if settings.SMTP_SSL:
            with smtplib.SMTP_SSL(settings.SMTP_HOST, settings.SMTP_PORT, timeout=15) as server:
                server.login(settings.SMTP_USER, settings.SMTP_PASSWORD)
                server.sendmail(settings.SMTP_USER, recipients, msg.as_string())
        else:
            with smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT, timeout=15) as server:
                server.ehlo()
                if settings.SMTP_TLS:
                    server.starttls()
                    server.ehlo()
                server.login(settings.SMTP_USER, settings.SMTP_PASSWORD)
                server.sendmail(settings.SMTP_USER, recipients, msg.as_string())
        logger.info("Order inquiry #%s email sent to %s", inquiry_id, recipients)
    except Exception as exc:
        logger.exception("Failed to send email for inquiry #%s: %s", inquiry_id, exc)
