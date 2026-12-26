"""Click viewer controls the way a visitor does: open the menu that holds the
control first, use it, and close the menu again so it covers nothing."""


def _reach(page, selector):
    """Make the control visible. Returns the toggle of the menu it opened, if any."""
    control = page.locator(selector).first
    if control.is_visible():
        return None
    if control.evaluate("el => !!el.closest('#word-search-box')"):
        page.click('#btn-highlight')
        return None
    toggle = control.evaluate(
        "el => MENUS.find(([, id]) => document.getElementById(id).contains(el))?.[0]")
    page.click('#' + toggle)
    return toggle


def _use(page, selector, action):
    toggle = _reach(page, selector)
    result = action(page.locator(selector).first)
    if toggle and page.locator(f'#{toggle}[aria-expanded="true"]').count():
        page.click('#' + toggle)
    return result


def click(page, selector):
    _use(page, selector, lambda control: control.click())


def set_checked(page, selector, on):
    _use(page, selector, lambda control: control.set_checked(on))


def select(page, selector, *args, **kwargs):
    _use(page, selector, lambda control: control.select_option(*args, **kwargs))


def fill(page, selector, text):
    _use(page, selector, lambda control: control.fill(text))
