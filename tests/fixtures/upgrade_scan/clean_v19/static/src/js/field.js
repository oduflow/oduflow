/** @odoo-module **/
// Old style was odoo.define('x', ...) with require('web.AbstractField'); comment must not match.
import { registry } from "@web/core/registry";
import { CharField } from "@web/views/fields/char/char_field";

registry.category("fields").add("clean_char", { component: CharField });
