# Footer: Simple

A reduced footer with nothing but the legal information: consumption and emission disclaimers, the wordmark, the copyright and the legal links. It suits a page that stands on its own, such as a campaign or a personalized landing page, where the site navigation would lead away from it. All texts and links are placeholders: the legal texts, the legal links and the pages they lead to, such as the imprint or the privacy policy, differ by market and have to be checked for each one.

- **Type:** Pattern
- **Components:** [`p-link-pure`](../../../components/p-link-pure/p-link-pure.md), [`p-text`](../../../components/p-text/p-text.md), [`p-wordmark`](../../../components/p-wordmark/p-wordmark.md)
- **Color schemes:** light and dark – see Conventions
- **Conventions and stylesheet:** shared by all examples, see [examples.md](../../../examples.md)

## Markup

```html
<html lang="en">
  <body class="bg-canvas">
    <main id="main"></main>
    <footer class="grid-template py-fluid-lg bg-canvas">
      <article class="col-extended grid gap-fluid-md mt-fluid-md" aria-label="Consumption and emission information">
        <p-text size="2xs" color="contrast-medium">
          The consumption and emission values stated were determined in accordance with the legally prescribed
          measurement procedures. Since September 1, 2017, certain new vehicles have been type-approved in accordance
          with the Worldwide Harmonized Vehicles Test Procedure (WLTP), a more realistic test procedure for measuring
          fuel/electricity consumption and CO₂ emissions. Since September 1, 2018, the WLTP has replaced the New
          European Driving Cycle (NEDC). Due to the more realistic testing conditions, the fuel/electricity consumption
          and CO₂ emission values measured according to the WLTP are, in many cases, higher than those measured
          according to the NEDC. As a result, vehicle taxation may change accordingly starting September 1, 2018.
          Further information on the differences between WLTP and NEDC can be found at www.porsche.com/wltp.
        </p-text>
        <p-text size="2xs" color="contrast-medium">
          Currently, regardless of the applied type-approval procedure, it remains mandatory to communicate NEDC values.
          The additional disclosure of WLTP values may be done on a voluntary basis until their mandatory use. In the
          case of new vehicles type-approved according to WLTP, NEDC values are derived from WLTP values and stated
          during the transitional period. Where NEDC values are stated as ranges, they do not refer to a specific
          individual vehicle and are not part of the offer. They serve solely for comparison purposes between different
          vehicle types. Optional equipment and accessories (attachments, tire formats, etc.) can alter relevant vehicle
          parameters such as weight, rolling resistance, and aerodynamics, and can influence fuel/electricity
          consumption, CO₂ emissions, and performance values of a vehicle in addition to weather and traffic conditions
          and individual driving behavior. Further information on the official fuel/electricity consumption and official
          specific CO₂ emissions of new passenger cars can be found in the &quot;Guide on fuel consumption, CO₂
          emissions and electricity consumption of new passenger cars,&quot; available free of charge at all sales
          outlets and from DAT.
        </p-text>
        <p-text size="2xs" color="contrast-medium">
          Neither the number of active users of this Porsche Connect Store nor the number of active users of the App
          Center available in the connected vehicle (Macan electric) upon activation of the Connect services exceeds the
          threshold of 45 million active users in the European Union as defined by the Digital Services Act (DSA).
          Important information regarding fully electric Porsche models can be found here.
        </p-text>
      </article>
      <div class="col-extended grid gap-fluid-md justify-items-center mt-fluid-md">
        <p-wordmark></p-wordmark>
        <p-text size="2xs" color="contrast-medium" align="center">© 2026 Porsche Sales and Marketplace, Inc.</p-text>
        <ul class="flex flex-wrap justify-center gap-fluid-md text-center">
          <li>
            <p-link-pure icon="none" size="xs" underline><a href="#">Legal notice</a></p-link-pure>
          </li>
          <li>
            <p-link-pure icon="none" size="xs" underline><a href="#">Privacy notice</a></p-link-pure>
          </li>
          <li>
            <p-link-pure icon="none" size="xs" underline><a href="#">Accessibility Statement</a></p-link-pure>
          </li>
          <li>
            <p-link-pure icon="none" size="xs" underline><a href="#">Open Source Software Notice</a></p-link-pure>
          </li>
        </ul>
      </div>
    </footer>
    <script type="module" src="main.js"></script>
  </body>
</html>
```

## Script

None – the components cover all of the behaviour.
