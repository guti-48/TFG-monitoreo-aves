// Ejecutar: node --test tests/test_xss_ui.cjs
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

const EVIL = '<img src=x onerror=alert(1)>';
const source = fs.readFileSync(path.join(__dirname, '../frontend/js/dashboard.js'), 'utf8');
const sandbox = {
    document: { getElementById: () => null, addEventListener() {}, createElement: () => ({ style: {} }), body: { appendChild() {} } },
    window: { location: { origin: 'http://localhost', hostname: 'localhost' }, addEventListener() {} },
    console,
};
vm.createContext(sandbox);
vm.runInContext(source, sandbox);

test('la especie corregida se escapa en la insignia de revisión', () => {
    const html = sandbox.buildReviewBadge({ id: 1, review: { status: 'corrected', corrected_species: EVIL } });
    assert.ok(!html.includes('<img') && html.includes('&lt;img'));
});

test('la sugerencia aprendida se escapa en la insignia y en el panel', () => {
    const detection = { id: 1, learned_suggestion: { status: 'corrected', corrected_species: EVIL, support_count: 3 } };
    for (const build of [sandbox.buildLearningSuggestionBadge, sandbox.buildLearningSuggestionPanel]) {
        const html = build(detection);
        assert.ok(!html.includes('<img') && html.includes('&lt;img'));
    }
});

test('las plantillas no insertan datos del nodo sin escapar', () => {
    for (const raw of ['${originalClean}', '${d.device_name', '${d.filename}', '${d.lista_especies', '${speciesPhotoUrl}', '${spectrogramUrl}', '${e.message}</div>']) {
        assert.ok(!source.includes(raw), raw);
    }
});
