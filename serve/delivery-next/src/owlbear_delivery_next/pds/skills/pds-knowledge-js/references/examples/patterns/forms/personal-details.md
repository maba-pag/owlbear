# Personal details form

A personal details and address form combining contact information, an international phone number split into country code and national number, and a structured postal address.

- **Type:** Pattern
- **Components:** [`p-button`](../../../components/p-button/p-button.md), [`p-button-pure`](../../../components/p-button-pure/p-button-pure.md), [`p-checkbox`](../../../components/p-checkbox/p-checkbox.md), [`p-fieldset`](../../../components/p-fieldset/p-fieldset.md), [`p-heading`](../../../components/p-heading/p-heading.md), [`p-input-email`](../../../components/p-input-email/p-input-email.md), [`p-input-tel`](../../../components/p-input-tel/p-input-tel.md), [`p-input-text`](../../../components/p-input-text/p-input-text.md), [`p-radio-group`](../../../components/p-radio-group/p-radio-group.md), [`p-select`](../../../components/p-select/p-select.md), [`p-text`](../../../components/p-text/p-text.md)
- **Color schemes:** light and dark – see Conventions
- **Conventions and stylesheet:** shared by all examples, see [examples.md](../../../examples.md)

## Markup

```html
<html lang="en">
  <body class="bg-canvas">
    <main id="main" class="grid-template gap-y-fluid-md py-fluid-lg">
      <div class="col-narrow lg:col-start-7 lg:col-end-13 grid gap-fluid-md">
        <div class="grid gap-static-xs">
          <p-heading tag="h1" size="lg">Personal details</p-heading>
          <p-text size="sm" color="contrast-medium">* Required fields</p-text>
        </div>
        <form id="personal-details-form" class="grid gap-[40px]" novalidate>
          <p-fieldset label="Contact information">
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
              <div class="grid xs:grid-cols-2 gap-static-md xs:gap-static-sm items-start">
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
              <div class="grid xs:grid-cols-[130px_minmax(0,1fr)] gap-static-md xs:gap-static-sm items-start">
                <p-select
                  name="country-code"
                  label="Phone number"
                  description="Country code"
                  value="+49"
                  required
                  data-error="Please select a country code."
                >
                  <p-select-option value="+49">+49</p-select-option>
                  <p-select-option value="+43">+43</p-select-option>
                  <p-select-option value="+41">+41</p-select-option>
                  <p-select-option value="+44">+44</p-select-option>
                  <p-select-option value="+1">+1</p-select-option>
                </p-select>
                <p-input-tel
                  class="xs:pt-[calc(var(--leading-normal)+var(--spacing-static-xs))]"
                  name="phone"
                  description="Phone number, e.g. 01512 3994 3392"
                  auto-complete="tel-national"
                  indicator
                  required
                  data-error="Please enter your phone number."
                  aria="{ 'aria-label': 'Phone number' }"
                ></p-input-tel>
              </div>
            </div>
          </p-fieldset>
          <p-fieldset label="Billing address">
            <div class="grid gap-static-md">
              <p-select name="country" label="Country" value="de">
                <p-select-option value="de">Germany</p-select-option>
                <p-select-option value="at">Austria</p-select-option>
                <p-select-option value="ch">Switzerland</p-select-option>
                <p-select-option value="gb">United Kingdom</p-select-option>
                <p-select-option value="us">United States</p-select-option>
              </p-select>
              <div class="grid xs:grid-cols-[minmax(0,1fr)_130px] gap-static-md xs:gap-static-sm items-start">
                <p-input-text
                  name="street"
                  label="Street"
                  auto-complete="billing address-line1"
                  required
                  data-error="Please enter your street."
                ></p-input-text>
                <p-input-text
                  name="house-number"
                  label="House number"
                  required
                  data-error="Please enter your house number."
                ></p-input-text>
              </div>
              <p-input-text
                name="address-line-2"
                label="Address line 2"
                auto-complete="billing address-line2"
              ></p-input-text>
              <div class="grid xs:grid-cols-[130px_minmax(0,1fr)] gap-static-md xs:gap-static-sm items-start">
                <p-input-text
                  name="postal-code"
                  label="Postal code"
                  auto-complete="billing postal-code"
                  required
                  data-error="Please enter your postal code."
                ></p-input-text>
                <p-input-text
                  name="city"
                  label="City"
                  auto-complete="billing address-level2"
                  required
                  data-error="Please enter your city."
                ></p-input-text>
              </div>
              <p-checkbox name="preferred-address" label="Set as preferred address"></p-checkbox>
            </div>
          </p-fieldset>
          <div class="grid gap-static-lg">
            <p-button class="w-full" type="submit">Continue</p-button>
            <p-button-pure type="reset" icon="none" class="justify-self-center">Dismiss Changes</p-button-pure>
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
