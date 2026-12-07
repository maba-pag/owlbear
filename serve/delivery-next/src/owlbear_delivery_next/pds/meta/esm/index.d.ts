declare const TAG_NAMES: readonly ["p-accordion", "p-ai-tag", "p-banner", "p-button", "p-button-pure", "p-button-tile", "p-canvas", "p-carousel", "p-checkbox", "p-crest", "p-display", "p-divider", "p-drilldown", "p-drilldown-item", "p-drilldown-link", "p-fieldset", "p-flag", "p-flyout", "p-heading", "p-icon", "p-inline-notification", "p-input-date", "p-input-email", "p-input-month", "p-input-number", "p-input-password", "p-input-search", "p-input-tel", "p-input-text", "p-input-time", "p-input-url", "p-input-week", "p-link", "p-link-pure", "p-link-tile", "p-link-tile-product", "p-modal", "p-model-signature", "p-multi-select", "p-multi-select-option", "p-optgroup", "p-pagination", "p-pin-code", "p-popover", "p-radio-group", "p-radio-group-option", "p-scroller", "p-segmented-control", "p-segmented-control-item", "p-select", "p-select-option", "p-sheet", "p-spinner", "p-stepper-horizontal", "p-stepper-horizontal-item", "p-switch", "p-table", "p-table-body", "p-table-cell", "p-table-head", "p-table-head-cell", "p-table-head-row", "p-table-row", "p-tabs", "p-tabs-bar", "p-tabs-item", "p-tag", "p-tag-dismissible", "p-text", "p-text-list", "p-text-list-item", "p-textarea", "p-toast", "p-toast-item", "p-wordmark"];
type TagName = typeof TAG_NAMES[number];

type PropOptions = {
    attribute?: string | null;
    mutable?: boolean;
    reflect?: boolean;
};
type PropMeta = {
    description?: string;
    type: string;
    defaultValue: boolean | number | string | object | null;
    allowedValues?: 'boolean' | 'number' | 'string' | object | string[] | number[];
    deprecatedValues?: string[];
    isRequired?: boolean;
    isDeprecated?: boolean;
    isExperimental?: boolean;
    isBreakpointCustomizable?: boolean;
    isAria?: boolean;
    isArray?: boolean;
    propOptions?: PropOptions;
};
type EventMeta = {
    description?: string;
    type: string;
    typeDetail?: string;
    isDeprecated?: boolean;
};
/**
 * @slot Annotation specified in `<component>.tsx`. Documented type includes a `name: string` field which is transformed into key of `slotsMeta`.
 * Metadata defining the relevant slot information in a component.
 */
type SlotMeta = {
    description?: string;
    isRequired?: boolean;
    allowedTagNames?: (TagName | keyof HTMLElementTagNameMap)[];
    hasAltProp?: boolean;
    isDeprecated?: boolean;
};
/**
 * @controlled Annotation specified in `<component>.tsx`.
 * Metadata defining a relationship between an event and one or more controlled properties in a component.
 */
type ControlledMeta = {
    props: string[];
    event: string;
    isInternallyMutated?: boolean;
};
/**
 * @css-variable Annotation specified in `<component>.styles.ts`. Documented type includes a `name: string` field which is transformed into key of `cssVariablesMeta`.
 * Metadata defining the relevant slot information in a component.
 */
type CssVariableMeta = {
    description?: string;
    defaultValue?: string;
    isDeprecated?: boolean;
};
type ComponentMeta = {
    isDeprecated?: boolean;
    deprecationMessage?: string;
    isExperimental?: boolean;
    isDelegatingFocus: boolean;
    isInternal: boolean;
    isChunked: boolean;
    requiredParent?: TagName | TagName[];
    requiredRootNode?: TagName[];
    requiredChild?: string;
    requiredChildSelector?: string;
    nestedComponents?: TagName[];
    propsMeta?: {
        [propName: string]: PropMeta;
    };
    internalProps?: {
        [propName: string]: boolean | number | string | object | null;
    };
    hostAttributes?: {
        [attrName: string]: string;
    };
    hasSlot: boolean;
    /** Each object key corresponds to a slot. Empty strings as key corresponds to the default slot. Be aware that this is a falsy value in js when working with the keys! */
    slotsMeta?: {
        [slotName: string]: SlotMeta;
    };
    eventsMeta?: {
        [eventName: string]: EventMeta;
    };
    hasEvent: boolean;
    controlledMeta?: ControlledMeta[];
    /** Each object key corresponds to a cssVariable. */
    cssVariablesMeta?: {
        [cssVariableName: string]: CssVariableMeta;
    };
    hasAriaProp: boolean;
    hasObserveAttributes: boolean;
    /**
     * Indicates if a component is form-associated and lets Stencil attach ElementInternals via `@AttachInternals()`.
     * For those components the `attachInternals` API must exist, so consumers have to mock it in test environments.
     *
     * Note: this is deliberately narrower than "uses the ElementInternals API". Components which attach internals
     * manually and defensively (via optional chaining and `try`/`catch`) keep working without the API being available
     * and therefore are not flagged.
     */
    hasElementInternals: boolean;
    observedAttributes?: string[];
    hasObserveChildren: boolean;
    styling: 'jss' | 'scss' | 'hybrid';
};
type ComponentsMeta = Record<TagName, ComponentMeta>;
declare const componentMeta: ComponentsMeta;
declare const getComponentMeta: (component: TagName) => ComponentMeta;

export { componentMeta, getComponentMeta };
export type { ComponentMeta, ComponentsMeta, ControlledMeta, CssVariableMeta, EventMeta, PropMeta, SlotMeta };
