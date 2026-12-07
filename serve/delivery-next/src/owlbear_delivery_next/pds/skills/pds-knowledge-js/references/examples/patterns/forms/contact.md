# Contact form

A contact inquiry form combining optional call preferences, a free-text message, service checkboxes, personal details and legal consent.

- **Type:** Pattern
- **Components:** [`p-button`](../../../components/p-button/p-button.md), [`p-checkbox`](../../../components/p-checkbox/p-checkbox.md), [`p-fieldset`](../../../components/p-fieldset/p-fieldset.md), [`p-heading`](../../../components/p-heading/p-heading.md), [`p-input-email`](../../../components/p-input-email/p-input-email.md), [`p-input-text`](../../../components/p-input-text/p-input-text.md), [`p-link-pure`](../../../components/p-link-pure/p-link-pure.md), [`p-radio-group`](../../../components/p-radio-group/p-radio-group.md), [`p-segmented-control`](../../../components/p-segmented-control/p-segmented-control.md), [`p-text`](../../../components/p-text/p-text.md), [`p-textarea`](../../../components/p-textarea/p-textarea.md)
- **Color schemes:** light and dark – see Conventions
- **Conventions and stylesheet:** shared by all examples, see [examples.md](../../../examples.md)

## Markup

```html
<html lang="en">
  <body class="bg-canvas">
    <main id="main" class="grid-template gap-y-fluid-md py-fluid-lg">
      <div class="col-narrow lg:col-start-7 lg:col-end-13 grid gap-fluid-md">
        <div class="grid gap-static-xs">
          <p-heading tag="h1" size="lg">Contact</p-heading>
          <p-text size="sm" color="contrast-medium">* Required fields</p-text>
        </div>
        <form id="contact-form" class="grid gap-[40px]" novalidate>
          <div class="grid gap-static-md">
            <p-segmented-control
              name="preferred-day"
              label="Preferred day for your call"
              value="2026-10-21"
              columns="3"
            >
              <p-segmented-control-item value="2026-10-21">21.10.2026</p-segmented-control-item>
              <p-segmented-control-item value="2026-10-22">22.10.2026</p-segmented-control-item>
              <p-segmented-control-item value="2026-10-23">23.10.2026</p-segmented-control-item>
            </p-segmented-control>
            <p-textarea name="message" label="Your message" placeholder="Some placeholder"></p-textarea>
            <p-fieldset class="[--p-fieldset-label-mb:var(--spacing-static-xs)]" label-size="small">
              <p-text tag="span" slot="label">Additional Services</p-text>
              <div class="grid xs:grid-cols-3 gap-static-sm">
                <p-checkbox name="services" value="finance-s" label="Finance S"></p-checkbox>
                <p-checkbox name="services" value="finance" label="Finance"></p-checkbox>
                <p-checkbox name="services" value="gap" label="GAP"></p-checkbox>
              </div>
            </p-fieldset>
          </div>
          <div class="grid gap-static-md">
            <p-radio-group name="salutation" label="Salutation" direction="row">
              <p-radio-group-option value="mrs">
                <span slot="label">
                  <span aria-hidden="true">Mrs</span>
                  <span class="sr-only">Missus</span>
                </span>
              </p-radio-group-option>
              <p-radio-group-option value="mr">
                <span slot="label">
                  <span aria-hidden="true">Mr</span>
                  <span class="sr-only">Mister</span>
                </span>
              </p-radio-group-option>
              <p-radio-group-option value="other" label="Other"></p-radio-group-option>
            </p-radio-group>
            <div class="grid xs:grid-cols-2 gap-static-md xs:gap-static-sm">
              <p-input-text
                name="first-name"
                label="First name"
                auto-complete="given-name"
                required
                data-error="Please enter your first name."
              ></p-input-text>
              <p-input-text
                name="last-name"
                label="Last name"
                auto-complete="family-name"
                required
                data-error="Please enter your last name."
              ></p-input-text>
            </div>
            <p-input-email
              name="email"
              label="Email"
              auto-complete="email"
              required
              data-error="Please enter your email address."
              data-error-format="Please enter a valid email address."
            ></p-input-email>
            <p-checkbox name="terms" required data-error="Please agree to the General Terms and Conditions.">
              <span slot="label">
                I have read the
                <p-link-pure icon="none" underline><a href="#">General Terms and Conditions</a></p-link-pure>
                and agree to them.
              </span>
            </p-checkbox>
          </div>
          <div class="grid gap-static-sm">
            <p-button class="w-full" type="submit">Send non-binding request</p-button>
            <p-text size="xs" color="contrast-medium">
              Our
              <p-link-pure icon="none" size="inherit" color="inherit" underline>
                <a href="#">privacy policy</a>
              </p-link-pure>
              explains how we process your personal data.
            </p-text>
          </div>
        </form>
      </div>
    </main>
    <script type="module" src="main.js"></script>
  </body>
</html>
```

## Script

```js
// DO NOT USE IN PRODUCTION!
// EXAMPLE CODE FOR DEMONSTRATION PURPOSE ONLY.

// Validates required and format constraints on PDS form controls.

// A checkbox is empty while it is unchecked: its value is set whether it is checked or not.
const isEmpty = (field) => {
  const value = field.value;
  return field.tagName === 'P-CHECKBOX'
    ? !field.checked
    : field.tagName === 'P-FIELDSET'
      ? !Array.from(field.querySelectorAll('p-checkbox')).some((checkbox) => checkbox.checked)
      : Array.isArray(value)
        ? value.length === 0
        : value === undefined || value === null || String(value).trim() === '';
};

const validateField = (field) => {
  const innerControls = Array.from(field.shadowRoot?.querySelectorAll('input, textarea') ?? []);
  const nativeInvalid = innerControls.some((control) => !control.checkValidity());
  const empty = isEmpty(field);

  const isInvalid = nativeInvalid || (field.required && empty);
  field.state = isInvalid ? 'error' : 'none';
  field.message = isInvalid
    ? (!empty && field.dataset.errorFormat) || field.dataset.error || `Please fill in ${field.label || 'this field'}.`
    : '';
  return !isInvalid;
};

for (const form of document.querySelectorAll('form[novalidate]')) {
  // Skip fields in a [hidden] ancestor so multi-step forms only validate the visible step.
  const getFields = () =>
    Array.from(form.querySelectorAll('[required], [data-error], [data-error-format]')).filter(
      (field) => !field.closest('[hidden]')
    );

  const onFieldBlur = (event) => {
    if (!(event instanceof CustomEvent)) return;
    const nextFocus = event.detail?.relatedTarget ?? event.relatedTarget;
    if (nextFocus?.closest?.('[type="reset"], [data-novalidate]')) return;

    const field = event.target;
    if (field.closest?.('[hidden]')) return;
    const canValidateOnBlur = field.dataset.dirty === 'true' || form.dataset.submitted === 'true' || !isEmpty(field);

    if (canValidateOnBlur && field.matches?.('[required], [data-error], [data-error-format]')) {
      validateField(field);
    }
    const fieldset = field.closest?.('p-fieldset[required]');
    if (fieldset && canValidateOnBlur && !fieldset.contains(nextFocus)) {
      validateField(fieldset);
    }
  };

  const onFieldUpdate = (event) => {
    const field = event.target;
    field.dataset.dirty = 'true';
    if (field.state === 'error') {
      validateField(field);
    }
    const fieldset = field.closest?.('p-fieldset[required]');
    if (fieldset) {
      fieldset.dataset.dirty = 'true';
      if (fieldset.state === 'error') {
        validateField(fieldset);
      }
    }
  };

  form.addEventListener('blur', onFieldBlur, true);
  form.addEventListener('change', onFieldUpdate);
  form.addEventListener('input', onFieldUpdate);

  form.addEventListener('reset', () => {
    delete form.dataset.submitted;
    for (const field of form.querySelectorAll('[required], [data-error], [data-error-format], [data-dirty]')) {
      delete field.dataset.dirty;
      field.state = 'none';
      field.message = '';
    }
  });

  form.addEventListener('submit', (event) => {
    event.preventDefault();
    form.dataset.submitted = 'true';
    const invalidFields = getFields().filter((field) => !validateField(field));
    const firstInvalid = invalidFields[0];
    if (firstInvalid) {
      (
        firstInvalid.querySelector('p-segmented-control-item:not([disabled]), p-checkbox:not([disabled])') ??
        firstInvalid
      ).focus();
      return;
    }
    delete form.dataset.submitted;
    form.dispatchEvent(new CustomEvent('formvalid', { bubbles: true }));
  });
}
```
