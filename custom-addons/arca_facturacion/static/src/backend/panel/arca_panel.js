import { Component, onWillStart, useState } from "@odoo/owl";
import { formatCurrency } from "@web/core/currency";
import { deserializeDate, formatDate, serializeDate, today } from "@web/core/l10n/dates";
import { _t } from "@web/core/l10n/translation";
import { Pager } from "@web/core/pager/pager";
import { registry } from "@web/core/registry";
import { KeepLast } from "@web/core/utils/concurrency";
import { useService } from "@web/core/utils/hooks";
import { useDebounced } from "@web/core/utils/timing";
import { useSetupAction } from "@web/search/action_hook";
import { Layout } from "@web/search/layout";
import { standardActionServiceProps } from "@web/webclient/actions/action_service";

const LIMIT = 20;
const ORIGENES = { pos: _t("Local (POS)"), web: _t("Web"), arca: _t("Fuera de Odoo") };

/** Smallest "round" step (1, 2, 2.5, 5 x 10^n) not below the value. */
function niceStep(value) {
    const power = 10 ** Math.floor(Math.log10(value));
    return [1, 2, 2.5, 5, 10].find((n) => n * power >= value) * power;
}

export class ArcaPanel extends Component {
    static template = "arca_facturacion.Panel";
    static components = { Layout, Pager };
    static props = { ...standardActionServiceProps };

    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.ui = useService("ui");
        this.keepLast = new KeepLast();
        this.origenes = Object.entries(ORIGENES).map(([id, label]) => ({ id, label }));
        this.periodos = [
            { id: "hoy", label: _t("Hoy") },
            { id: "semana", label: _t("Esta semana") },
            { id: "mes", label: _t("Este mes") },
            { id: "mes_pasado", label: _t("Mes pasado") },
            { id: "anio", label: _t("Este año") },
            { id: "doce", label: _t("Últimos 12 meses") },
        ];
        this.state = useState({
            filtros: {
                emisor_id: false,
                origen: "",
                clase: "",
                buscar: "",
                periodo: "mes",
                ...this.rango("mes"),
                ...this.props.state?.filtros,
            },
            orden: this.props.state?.orden || "fecha",
            desc: this.props.state?.desc ?? true,
            offset: this.props.state?.offset || 0,
            datos: null,
            cargando: false,
        });
        this.buscarDebounced = useDebounced((value) => this.filtrar({ buscar: value }), 350);
        // Coming back from a comprobante keeps the filters.
        useSetupAction({
            getLocalState: () => ({
                filtros: { ...this.state.filtros },
                orden: this.state.orden,
                desc: this.state.desc,
                offset: this.state.offset,
            }),
        });
        onWillStart(() => this.cargar());
    }

    // -- period ---------------------------------------------------------------

    /**
     * Period and the one it is compared to. A running month is compared with
     * the same days of the previous one, not with the whole month.
     */
    rango(id) {
        const hoy = today();
        const unidades = { semana: "week", mes: "month", anio: "year" };
        let desde = hoy;
        let hasta = hoy;
        let atras = { days: 1 };
        if (unidades[id]) {
            desde = hoy.startOf(unidades[id]);
            atras = { [`${unidades[id]}s`]: 1 };
        } else if (id === "mes_pasado") {
            desde = hoy.minus({ months: 1 }).startOf("month");
            hasta = desde.endOf("month");
            atras = { months: 1 };
        } else if (id === "doce") {
            desde = hoy.minus({ months: 11 }).startOf("month");
            atras = { years: 1 };
        }
        const previoHasta =
            id === "mes_pasado" ? desde.minus({ days: 1 }) : hasta.minus(atras);
        return this.serializar(desde, hasta, desde.minus(atras), previoHasta);
    }

    serializar(desde, hasta, previoDesde, previoHasta) {
        return {
            desde: serializeDate(desde),
            hasta: serializeDate(hasta),
            previo_desde: serializeDate(previoDesde),
            previo_hasta: serializeDate(previoHasta),
        };
    }

    elegirPeriodo(periodo) {
        this.filtrar({ periodo, ...this.rango(periodo) });
    }

    cambiarFecha(campo, value) {
        if (!value) {
            return;
        }
        const filtros = { ...this.state.filtros, [campo]: value };
        let desde = deserializeDate(filtros.desde);
        let hasta = deserializeDate(filtros.hasta);
        if (desde > hasta) {
            [desde, hasta] = campo === "desde" ? [desde, desde] : [hasta, hasta];
        }
        const dias = Math.round(hasta.diff(desde, "days").days) + 1;
        this.filtrar({
            periodo: "otro",
            ...this.serializar(desde, hasta, desde.minus({ days: dias }), desde.minus({ days: 1 })),
        });
    }

    get textoPeriodo() {
        const { desde, hasta } = this.state.filtros;
        return desde === hasta ? this.fecha(desde) : `${this.fecha(desde)} – ${this.fecha(hasta)}`;
    }

    get textoPrevio() {
        const { previo_desde, previo_hasta } = this.state.filtros;
        return _t("Comparado con %(desde)s – %(hasta)s", {
            desde: this.fecha(previo_desde),
            hasta: this.fecha(previo_hasta),
        });
    }

    // -- data -----------------------------------------------------------------

    async cargar() {
        this.state.cargando = true;
        try {
            this.state.datos = await this.keepLast.add(
                this.orm.call("arca.comprobante", "arca_panel_datos", [{ ...this.state.filtros }], {
                    offset: this.state.offset,
                    limit: LIMIT,
                    orden: this.state.orden,
                    desc: this.state.desc,
                })
            );
        } finally {
            this.state.cargando = false;
        }
    }

    filtrar(cambios) {
        Object.assign(this.state.filtros, cambios);
        this.state.offset = 0;
        return this.cargar();
    }

    get hayFiltros() {
        const { emisor_id, origen, clase, buscar } = this.state.filtros;
        return Boolean(emisor_id || origen || clase || buscar);
    }

    limpiar() {
        this.filtrar({ emisor_id: false, origen: "", clase: "", buscar: "" });
    }

    elegirEmisor(id) {
        this.filtrar({ emisor_id: this.state.filtros.emisor_id === id ? false : id });
    }

    ordenar(orden) {
        this.state.desc = this.state.orden === orden ? !this.state.desc : true;
        this.state.orden = orden;
        this.state.offset = 0;
        this.cargar();
    }

    iconoOrden(orden) {
        if (this.state.orden !== orden) {
            return "fa-sort text-muted opacity-50";
        }
        return this.state.desc ? "fa-sort-desc" : "fa-sort-asc";
    }

    get pager() {
        return {
            offset: this.state.offset,
            limit: LIMIT,
            total: this.state.datos.cantidad,
            isEditable: false,
            onUpdate: ({ offset }) => {
                this.state.offset = offset;
                return this.cargar();
            },
        };
    }

    // -- display --------------------------------------------------------------

    plata(value) {
        return formatCurrency(value, this.state.datos.currency_id);
    }

    fecha(value) {
        return formatDate(deserializeDate(value));
    }

    origen(id) {
        return ORIGENES[id] || id;
    }

    cuit(value) {
        return `${value.slice(0, 2)}-${value.slice(2, 10)}-${value.slice(10)}`;
    }

    get emisorElegido() {
        return this.state.datos.cards.find((c) => c.id === this.state.filtros.emisor_id);
    }

    origenesCard(card) {
        return Object.keys(ORIGENES)
            .filter((id) => card.origenes[id])
            .map((id) => ({ id, label: ORIGENES[id], total: card.origenes[id] }));
    }

    /** Change against the previous period; nothing to say without a base. */
    variacion(card) {
        if (card.previo <= 0) {
            return false;
        }
        const pct = Math.round(((card.total - card.previo) / card.previo) * 100);
        return {
            icon: pct > 0 ? "fa-arrow-up" : pct < 0 ? "fa-arrow-down" : "fa-minus",
            text: `${Math.abs(pct)}%`,
        };
    }

    get grafico() {
        const { unidad, puntos } = this.state.datos.serie;
        const values = puntos.map((p) => p.total);
        const max = Math.max(...values, 0);
        const min = Math.min(...values, 0);
        if (!max && !min) {
            return false;
        }
        const step = niceStep((max - min) / 4);
        const top = Math.ceil(max / step) * step;
        const bottom = Math.floor(min / step) * step;
        const range = top - bottom;
        const compact = new Intl.NumberFormat("es-AR", {
            notation: "compact",
            maximumFractionDigits: 1,
        });
        const lines = [];
        for (let i = 0; i <= Math.round(range / step); i++) {
            const value = bottom + i * step;
            lines.push({
                value,
                label: compact.format(value),
                style: `bottom:${((value - bottom) / range) * 100}%`,
                zero: Math.abs(value) < step / 2,
            });
        }
        const every = Math.ceil(puntos.length / (this.ui.isSmall ? 4 : 10));
        const format = unidad === "day" ? "d LLL" : "LLL yy";
        const bars = puntos.map((p, index) => {
            const date = deserializeDate(p.fecha);
            const height = (Math.abs(p.total) / range) * 100;
            const base = ((Math.min(p.total, 0) - bottom) / range) * 100;
            return {
                key: p.fecha,
                total: p.total,
                negative: p.total < 0,
                style: `bottom:${base}%;height:${height}%`,
                label: index % every === 0 ? date.toFormat(format) : "",
                title: date.toFormat(unidad === "day" ? "cccc d 'de' LLLL" : "LLLL yyyy"),
                edge: index > puntos.length * 0.8 ? "end" : index < puntos.length * 0.2 ? "start" : "",
            };
        });
        return {
            lines,
            bars,
            title: unidad === "day" ? _t("Facturado por día") : _t("Facturado por mes"),
        };
    }

    // -- navigation -----------------------------------------------------------

    abrir(id) {
        this.action.doAction({
            type: "ir.actions.act_window",
            res_model: "arca.comprobante",
            res_id: id,
            views: [[false, "form"]],
        });
    }

    abrirProblemas(card) {
        this.action.doAction({
            type: "ir.actions.act_window",
            name: _t("Sin autorizar: %s", card.name),
            res_model: "arca.comprobante",
            views: [
                [false, "list"],
                [false, "form"],
            ],
            domain: [
                ["emisor_id", "=", card.id],
                ["state", "in", ["error", "en_cola"]],
            ],
        });
    }

    /** Pivot, graph and list (with export) for the same period and emisor. */
    async abrirDetalle() {
        const { desde, hasta, emisor_id, origen } = this.state.filtros;
        const action = await this.action.loadAction("arca_facturacion.action_arca_resumen");
        const domain = [
            ["state", "=", "autorizado"],
            ["fecha", ">=", desde],
            ["fecha", "<=", hasta],
        ];
        if (emisor_id) {
            domain.push(["emisor_id", "=", emisor_id]);
        }
        if (origen) {
            domain.push(["origen", "=", origen]);
        }
        this.action.doAction({
            ...action,
            name: _t("Detalle %s", this.textoPeriodo),
            domain,
            context: {},
        });
    }
}

registry.category("actions").add("arca_facturacion.panel", ArcaPanel);
