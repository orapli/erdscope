#!/usr/bin/env python3
"""Regenerate the live demo (docs/demo.html).

The demo uses a small e-commerce schema expressed as information_schema-style
rows, so it exercises exactly the same code path as a live MySQL connection.

    python3 docs/gen_demo.py
"""
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('erd', ROOT / 'erd.py')
erd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(erd)

T = [  # TABLE_NAME, TABLE_COMMENT
    ('users', 'Customer accounts'),
    ('addresses', 'Shipping / billing addresses'),
    ('products', 'Sellable products'),
    ('categories', 'Product category tree'),
    ('product_categories', 'Join table: products <-> categories'),
    ('orders', 'Customer orders'),
    ('order_items', 'Order line items'),
    ('payments', 'Payment attempts per order'),
    ('shipments', ''),
    ('reviews', 'Product reviews written by customers'),
    ('coupons', 'Discount coupons'),
    ('order_coupons', 'Join table: orders <-> coupons'),
    ('activity_logs', 'Append-only audit trail (no FK constraints on purpose)'),
]

def c(t, name, dtype, ctype, null='YES', key='', default='', extra='', comment=''):
    return (t, name, dtype, ctype, null, key, default, extra, comment)

def pk(t):
    return c(t, 'id', 'bigint', 'bigint', 'NO', 'PRI', '', 'auto_increment')

C = [
    pk('users'),
    c('users', 'email', 'varchar', 'varchar(255)', 'NO', 'UNI', comment='Login e-mail, unique'),
    c('users', 'name', 'varchar', 'varchar(100)', 'NO'),
    c('users', 'status', 'tinyint', 'tinyint', 'NO', '', '1', '', '1: active, 2: suspended'),
    c('users', 'created_at', 'datetime', 'datetime', 'NO'),
    pk('addresses'),
    c('addresses', 'user_id', 'bigint', 'bigint', 'NO', 'MUL'),
    c('addresses', 'kind', 'varchar', 'varchar(20)', 'NO', '', 'shipping', '', 'shipping | billing'),
    c('addresses', 'line1', 'varchar', 'varchar(200)', 'NO'),
    c('addresses', 'city', 'varchar', 'varchar(100)', 'NO'),
    c('addresses', 'country', 'char', 'char(2)', 'NO', '', 'JP', '', 'ISO 3166-1 alpha-2'),
    pk('products'),
    c('products', 'sku', 'varchar', 'varchar(40)', 'NO', 'UNI', comment='Stock keeping unit'),
    c('products', 'title', 'varchar', 'varchar(200)', 'NO'),
    c('products', 'price_cents', 'integer', 'int', 'NO', '', '0', '', 'Price in the smallest currency unit'),
    c('products', 'stock', 'integer', 'int', 'NO', '', '0'),
    c('products', 'discontinued', 'tinyint', 'tinyint(1)', 'NO', '', '0'),
    pk('categories'),
    c('categories', 'parent_id', 'bigint', 'bigint', comment='Self-reference: parent category'),
    c('categories', 'name', 'varchar', 'varchar(100)', 'NO'),
    c('product_categories', 'product_id', 'bigint', 'bigint', 'NO', 'PRI'),
    c('product_categories', 'category_id', 'bigint', 'bigint', 'NO', 'PRI'),
    pk('orders'),
    c('orders', 'user_id', 'bigint', 'bigint', 'NO', 'MUL'),
    c('orders', 'address_id', 'bigint', 'bigint', 'NO', comment='Ship-to address'),
    c('orders', 'state', 'varchar', 'varchar(20)', 'NO', '', 'cart', '', 'cart | placed | paid | shipped'),
    c('orders', 'total_cents', 'integer', 'int', 'NO', '', '0'),
    c('orders', 'placed_at', 'datetime', 'datetime'),
    pk('order_items'),
    c('order_items', 'order_id', 'bigint', 'bigint', 'NO', 'MUL'),
    c('order_items', 'product_id', 'bigint', 'bigint', 'NO', 'MUL'),
    c('order_items', 'quantity', 'integer', 'int', 'NO', '', '1'),
    c('order_items', 'unit_price_cents', 'integer', 'int', 'NO', comment='Price snapshot at purchase time'),
    pk('payments'),
    c('payments', 'order_id', 'bigint', 'bigint', 'NO', 'MUL'),
    c('payments', 'provider', 'varchar', 'varchar(30)', 'NO', '', '', '', 'stripe | paypal | ...'),
    c('payments', 'amount_cents', 'integer', 'int', 'NO'),
    c('payments', 'captured_at', 'datetime', 'datetime'),
    pk('shipments'),
    c('shipments', 'order_id', 'bigint', 'bigint', 'NO', 'UNI', comment='One shipment per order'),
    c('shipments', 'carrier', 'varchar', 'varchar(30)', 'NO'),
    c('shipments', 'tracking_no', 'varchar', 'varchar(60)'),
    c('shipments', 'shipped_at', 'datetime', 'datetime'),
    pk('reviews'),
    c('reviews', 'product_id', 'bigint', 'bigint', 'NO', 'MUL'),
    c('reviews', 'user_id', 'bigint', 'bigint', 'NO', 'MUL'),
    c('reviews', 'rating', 'tinyint', 'tinyint', 'NO', '', '', '', '1-5 stars'),
    c('reviews', 'body', 'text', 'text'),
    pk('coupons'),
    c('coupons', 'code', 'varchar', 'varchar(30)', 'NO', 'UNI'),
    c('coupons', 'discount_cents', 'integer', 'int', 'NO'),
    c('coupons', 'expires_at', 'datetime', 'datetime'),
    c('order_coupons', 'order_id', 'bigint', 'bigint', 'NO', 'PRI'),
    c('order_coupons', 'coupon_id', 'bigint', 'bigint', 'NO', 'PRI'),
    pk('activity_logs'),
    c('activity_logs', 'user_id', 'bigint', 'bigint', comment='No FK constraint — edge is inferred from the name'),
    c('activity_logs', 'order_id', 'bigint', 'bigint'),
    c('activity_logs', 'action', 'varchar', 'varchar(50)', 'NO'),
    c('activity_logs', 'created_at', 'datetime', 'datetime', 'NO'),
]

FK = [
    ('addresses', 'user_id', 'users'),
    ('categories', 'parent_id', 'categories'),
    ('product_categories', 'product_id', 'products'),
    ('product_categories', 'category_id', 'categories'),
    ('orders', 'user_id', 'users'),
    ('orders', 'address_id', 'addresses'),
    ('order_items', 'order_id', 'orders'),
    ('order_items', 'product_id', 'products'),
    ('payments', 'order_id', 'orders'),
    ('shipments', 'order_id', 'orders'),
    ('reviews', 'product_id', 'products'),
    ('reviews', 'user_id', 'users'),
    ('order_coupons', 'order_id', 'orders'),
    ('order_coupons', 'coupon_id', 'coupons'),
]

IX = [
    ('users', 'PRIMARY', 0, 1, 'id'),
    ('users', 'uk_users_email', 0, 1, 'email'),
    ('addresses', 'idx_addresses_user_kind', 1, 1, 'user_id'),
    ('addresses', 'idx_addresses_user_kind', 1, 2, 'kind'),
    ('products', 'uk_products_sku', 0, 1, 'sku'),
    ('orders', 'idx_orders_user_state', 1, 1, 'user_id'),
    ('orders', 'idx_orders_user_state', 1, 2, 'state'),
    ('order_items', 'idx_order_items_order', 1, 1, 'order_id'),
    ('reviews', 'uk_reviews_product_user', 0, 1, 'product_id'),
    ('reviews', 'uk_reviews_product_user', 0, 2, 'user_id'),
    ('activity_logs', 'idx_logs_created', 1, 1, 'created_at'),
    # both columns are marked UNI above — a real DB always backs that with a
    # matching unique index, which is also what tells the tool "this FK is
    # 1:1" (shipments.order_id) rather than the default many:1
    ('shipments', 'uk_shipments_order_id', 0, 1, 'order_id'),
    ('coupons', 'uk_coupons_code', 0, 1, 'code'),
]

# Design notes (notes Phase 1) — a small, illustrative set so the live demo
# actually shows the feature: a global note in the legend, table notes in the
# right pane, and a relation note under an association. Kept short and generic
# (the ADR link points at example.com on purpose).
NOTES = [
    {'id': 'design-intro',
     'target': {'type': 'global'},
     'text': 'Design notes travel with the schema: attach decisions, operational '
             'rules, and ADR links to tables and relationships, then read them back '
             'right here in the diagram.'},
    {'id': 'activity-retention',
     'target': {'type': 'table', 'table': 'activity_logs'},
     'title': 'Retention & audit',
     'text': 'Append-only audit trail — rows are never updated or deleted, and it '
             'deliberately carries no FK constraints so a write never blocks on a '
             'referential check. Retained 7 years for compliance.',
     'links': [{'label': 'ADR-014: audit logging', 'url': 'https://example.com/adr/014'}]},
    {'id': 'order-lifecycle',
     'target': {'type': 'table', 'table': 'orders'},
     'title': 'Order state machine',
     'text': 'state drives fulfillment: cart -> placed -> paid -> shipped. An order '
             'is created in "cart" and is never hard-deleted, so history stays intact.'},
    {'id': 'customer-anonymization',
     'target': {'type': 'relation', 'source_table': 'orders',
                'target_table': 'users', 'foreign_key': 'user_id'},
     'title': 'Customer retention',
     'text': 'When a customer deletes their account we anonymize the user row, but '
             'their orders are kept for accounting and warranty history.'},
]

# Visual groups (groups Phase 1) — one illustrative group so the live demo
# shows the feature: the order-fulfillment tables boxed together. Every table
# here belongs to exactly ONE group (Phase 1 forbids overlapping membership).
# Phase 1 has no layout affinity yet (DESIGN_ROADMAP §P2 follow-up), so a
# group frame just wraps its members wherever the layout already placed them —
# a group whose members are scattered would balloon into a frame that also
# encloses unrelated tables. The catalog trio (products + its category join +
# categories) lands as a tight vertical cluster under the default layout, so it
# frames cleanly. Revisit once layout affinity keeps members together.
GROUPS = [
    {'id': 'catalog', 'title': 'Catalog',
     'tables': ['products', 'product_categories', 'categories']},
]

tables = erd.mysql_ir(T, C, FK, IX)
args = SimpleNamespace(output=str(ROOT / 'docs' / 'demo.html'),
                       models=None, excel=None, max_rows=15,
                       only=None, exclude=None,
                       infer_fk=True)  # showcase the feature: activity_logs' *_id
                                       # columns are deliberately FK-less in the schema
# notes Phase 1 (Sol finding #3): _finish now resolves/validates notes itself,
# AFTER infer_fk — pass the RAW NOTES list (not pre-resolved) so this exercises
# the same post-infer resolution path the real CLI pipeline uses. groups
# Phase 1 mirrors that exactly with the RAW GROUPS list.
erd._finish(tables, args, 'demo_shop', notes=NOTES, notes_label='demo',
            groups=GROUPS, groups_label='demo')

# The hosted page is where most people meet erdscope, so unlike a generated
# diagram it says what it is: to search engines and link previews in the head,
# to visitors with a link to the project next to the title.
SITE = 'https://orapli.github.io/erdscope/'
PAGE_TITLE = 'erdscope live demo: an interactive ER diagram in one HTML file'
TAGLINE = 'Your SQL, database, or code as one interactive ER diagram file.'
PAGE_DESC = (f'{TAGLINE} Explore a sample shop schema; works with MySQL, PostgreSQL, SQLite, '
             '.sql files, Rails, Prisma, Django, SQLAlchemy and Laravel.')
HEAD = f"""<title>{PAGE_TITLE}</title>
<meta name="description" content="{PAGE_DESC}">
<link rel="canonical" href="{SITE}demo.html">
<meta property="og:type" content="website">
<meta property="og:url" content="{SITE}demo.html">
<meta property="og:title" content="{PAGE_TITLE}">
<meta property="og:description" content="{PAGE_DESC}">
<meta property="og:image" content="{SITE}img/social.png">
<meta property="og:image:width" content="1200">
<meta property="og:image:height" content="630">
<meta name="twitter:card" content="summary_large_image">
<style>
#demo-home{{font:700 15px/1 ui-monospace,Menlo,Consolas,monospace;color:#fff;text-decoration:none}}
#demo-cta{{padding:4px 10px;border-radius:5px;background:#3b82f6;color:#fff;font-size:12px;
  font-weight:600;text-decoration:none;white-space:nowrap}}
#demo-cta:hover{{background:#2563eb}}
@media (max-width:760px){{#demo-home{{display:none}}
#demo-cta{{position:fixed;left:50%;transform:translateX(-50%);bottom:66px;padding:9px 16px;
  border-radius:20px;font-size:14px;z-index:5;box-shadow:0 2px 10px rgba(15,23,42,.3)}}}}
</style>"""
INVITE = {f.stem: json.loads(f.read_text(encoding='utf-8'))['try']['invite']
          for f in sorted((ROOT / 'src' / 'erdscope' / 'locales').glob('*.json'))}
CTA = f'<a id="demo-home" target="_top" href="index.html">erdscope</a>\n  <h1>demo_shop — ERD</h1>\n  <a id="demo-cta" target="_top" href="try.html">{INVITE["en"]}</a>'
# the link follows the language of the viewer around it
INVITE_JS = f"""<script>
{{ const text = {json.dumps(INVITE, ensure_ascii=False)}, show = () => {{
  document.getElementById('demo-cta').textContent = text[document.documentElement.lang];
}};
show();
// Inside the front page: the page around it has both links, and the first look is at one
// table with its relations. A phone gets close enough to read it.
if (self !== top) {{
  for (const id of ['demo-home', 'demo-cta']) document.getElementById(id).style.display = 'none';
  addEventListener('load', () => setTimeout(() => {{
    selectOnly('orders');
    if (innerWidth > 760) return;
    const box = svg.getBoundingClientRect(), at = nodePos.orders;
    vs = 0.8; vx = box.width / 2 - at.x * vs; vy = box.height / 2 - at.y * vs;
    setTransform();
  }}, 100));
}}
new MutationObserver(show).observe(document.documentElement, {{attributeFilter: ['lang']}}); }}
</script>
</body>
</html>"""
out = ROOT / 'docs' / 'demo.html'
html = out.read_text(encoding='utf-8')
for old, new in (('<title>demo_shop — ERD</title>', HEAD), ('<h1>demo_shop — ERD</h1>', CTA),
                 ('</script>\n</body>\n</html>', '</script>\n' + INVITE_JS)):
    if html.count(old) != 1:
        sys.exit(f'gen_demo.py: expected exactly one {old} in the generated page')
    html = html.replace(old, new)
with out.open('w', encoding='utf-8', newline='') as f:  # write_text(newline=) needs Python 3.10
    f.write(html)
print('demo written to docs/demo.html', file=sys.stderr)

# The README screenshot and the link-preview image are taken from the file this
# script just wrote, so they can't drift from the actual UI. Soft dependency on
# Playwright (same pattern as tests/test_e2e.py) — skip with a note if missing.
try:
    import base64
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={'width': 1440, 'height': 900},
                                device_scale_factor=2, color_scheme='light')
        page.goto(out.resolve().as_uri())
        page.wait_for_function('typeof nodePos.users !== "undefined"')
        page.add_style_tag(content='#demo-cta,#demo-home{display:none}')
        page.click('.er-node[data-name="orders"]')
        page.wait_for_timeout(400)
        shot = page.screenshot(path=str(ROOT / 'docs' / 'screenshot.png'))
        print('demo written to docs/screenshot.png', file=sys.stderr)
        page.evaluate("setLang('ja', false)")
        page.screenshot(path=str(ROOT / 'docs' / 'screenshot.ja.png'))
        print('demo written to docs/screenshot.ja.png', file=sys.stderr)

        card = browser.new_page(viewport={'width': 1200, 'height': 630})
        card.set_content(f"""<body style="margin:0;height:630px;overflow:hidden;background:#1d4ed8;
            color:#f8fafc;font-family:system-ui,sans-serif;box-sizing:border-box;padding:48px 60px">
            <div style="font-size:60px;font-weight:700;letter-spacing:-1px">erdscope</div>
            <div style="font-size:31px;margin:8px 0 36px;color:#dbe6ff">{TAGLINE}</div>
            <img src="data:image/png;base64,{base64.b64encode(shot).decode()}"
              style="width:1080px;border-radius:10px;display:block"></body>""")
        card.wait_for_function('document.images[0].complete')
        (ROOT / 'docs' / 'img').mkdir(exist_ok=True)
        card.screenshot(path=str(ROOT / 'docs' / 'img' / 'social.png'))
        print('demo written to docs/img/social.png', file=sys.stderr)
        browser.close()
except ImportError:
    print('playwright not installed — skipping the screenshots '
          '(pip install playwright && playwright install chromium)', file=sys.stderr)
except Exception as e:
    # Browser present but unlaunchable (e.g. sandbox / OS-permission error in a
    # restricted CI): skip the screenshot instead of crashing the whole demo
    # regen — demo.html was already written above. Sol's re-review flagged the
    # full-suite byte-identical test failing here only because a launch error
    # escaped instead of being skipped like a missing Playwright would be.
    print(f'skipping the screenshots — browser unavailable '
          f'({type(e).__name__}: {e})', file=sys.stderr)
