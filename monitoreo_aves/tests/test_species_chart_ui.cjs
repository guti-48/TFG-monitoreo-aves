// Ejecutar: node --test tests/test_species_chart_ui.cjs
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function dashboard() {
    const list = {
        writes: 0, html: '', classes: new Set(),
        set innerHTML(value) { this.html = value; this.writes++; },
        get innerHTML() { return this.html; },
    };
    list.classList = { toggle: (name, on) => (on ? list.classes.add(name) : list.classes.delete(name)) };
    const toggle = { hidden: true, setAttribute(key, value) { this[key] = value; } };
    const fields = { 'species-ranking': list, 'species-chart-toggle': toggle };
    const store = {};
    const sandbox = {
        console,
        fetch: () => new Promise(() => {}),
        localStorage: { getItem: k => store[k] ?? null, setItem: (k, v) => { store[k] = v; } },
        document: {
            getElementById: id => fields[id], addEventListener() {}, querySelectorAll: () => [],
            createElement: () => ({ style: {} }), body: { appendChild() {} },
        },
        window: {
            innerWidth: 1200,
            location: { origin: 'http://localhost', hostname: 'localhost' },
            addEventListener() {},
        },
    };
    vm.createContext(sandbox);
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../frontend/js/dashboard.js'), 'utf8'), sandbox);
    vm.runInContext('speciesNames = { "House Sparrow": ["Passer domesticus", "Gorrión Común"] }; currentView = "otra";', sandbox);
    return { sandbox, fields, list, toggle };
}

const rows = html => (html.match(/<li class="species-rank-row/g) || []).length;

test('el sondeo sin cambios no reescribe el ranking', () => {
    const { sandbox, list } = dashboard();
    sandbox.updateChart({ 'House Sparrow': 5, Dove: 2 }, 3);
    for (let i = 0; i < 15; i++) sandbox.updateChart({ Dove: 2, 'House Sparrow': 5 }, 3);
    assert.equal(list.writes, 1);
});

test('muestra nombre traducido, cientifico, porcentaje sobre el total y el ruido al final', () => {
    const { sandbox, list } = dashboard();
    sandbox.updateChart({ 'House Sparrow': 6, Dove: 2 }, 2);
    assert.match(list.html, /Gorrión Común/);
    assert.match(list.html, /Passer domesticus/);
    assert.match(list.html, /<strong>6<\/strong> · 60\.0%/);
    assert.ok(list.html.lastIndexOf('is-noise') > list.html.indexOf('Dove'));
    assert.equal(rows(list.html), 3);
});

test('cambiar a ingles reescribe los nombres', () => {
    const { sandbox, list } = dashboard();
    sandbox.updateChart({ 'House Sparrow': 1 });
    sandbox.setSpeciesLang('en');
    sandbox.updateChart({ 'House Sparrow': 1 });
    assert.match(list.html, /House Sparrow/);
    assert.doesNotMatch(list.html, /Gorrión/);
});

test('agrupa en "Otras especies" y mostrar mas lista todas', () => {
    const { sandbox, list, toggle } = dashboard();
    const counts = Object.fromEntries(Array.from({ length: 10 }, (_, i) => [`Bird ${i}`, 20 - i]));
    sandbox.updateChart(counts, 4);
    assert.equal(rows(list.html), 7 + 1 + 1);
    assert.match(list.html, /Otras especies/);
    assert.equal(toggle.hidden, false);
    assert.equal(toggle['aria-expanded'], 'false');
    sandbox.toggleSpeciesChartDetails();
    assert.equal(rows(list.html), 10 + 1);
    assert.doesNotMatch(list.html, /Otras especies/);
    assert.equal(toggle['aria-expanded'], 'true');
    assert.ok(list.classes.has('is-expanded'));
    sandbox.toggleSpeciesChartDetails();
    assert.equal(rows(list.html), 9);
});

test('una sola especie extra no se agrupa en "Otras"', () => {
    const { sandbox, list, toggle } = dashboard();
    const counts = Object.fromEntries(Array.from({ length: 8 }, (_, i) => [`Bird ${i}`, 10 - i]));
    sandbox.updateChart(counts);
    assert.equal(rows(list.html), 8);
    assert.equal(toggle.hidden, true);
});

test('vacio muestra mensaje y oculta mostrar mas', () => {
    const { sandbox, list, toggle } = dashboard();
    sandbox.updateChart({ Sparrow: 1 });
    sandbox.updateChart({});
    assert.match(list.html, /Sin detecciones/);
    assert.equal(toggle.hidden, true);
});

test('no falla si la tarjeta no esta en pantalla', () => {
    const { sandbox, fields } = dashboard();
    delete fields['species-ranking'];
    sandbox.updateChart({ Sparrow: 1 });
});
