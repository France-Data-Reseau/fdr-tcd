// Échappement HTML et URL sûres (static/js/securite_html.js).
// Lancement : node --test tests/js/*.test.mjs (CI, et pytest si Node est présent).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { chargerModule } from './charger.mjs';

const { esc, escAttr, urlSure } = chargerModule('securite_html.js', 'SecuriteHtml');

test('esc échappe &, < et >', () => {
    assert.equal(esc('<script>alert(1)</script>'), '&lt;script&gt;alert(1)&lt;/script&gt;');
    assert.equal(esc('a & b'), 'a &amp; b');
    assert.equal(esc('<img src=x onerror=alert(1)>'), '&lt;img src=x onerror=alert(1)&gt;');
});

test("esc échappe l'esperluette d'une entité déjà présente (aucun double décodage)", () => {
    assert.equal(esc('&lt;b&gt;'), '&amp;lt;b&amp;gt;');
    assert.equal(esc('&amp;'), '&amp;amp;');
});

test("esc rend l'espace insécable en &nbsp; (comme innerHTML)", () => {
    assert.equal(esc('a b'), 'a&nbsp;b');
});

test("esc laisse les guillemets : réservé au texte, jamais à un attribut", () => {
    assert.equal(esc('"guillemets" et \'apostrophes\''), '"guillemets" et \'apostrophes\'');
});

test('esc : null et undefined donnent une chaîne vide, le reste est converti', () => {
    assert.equal(esc(null), '');
    assert.equal(esc(undefined), '');
    assert.equal(esc(''), '');
    assert.equal(esc(0), '0');
    assert.equal(esc(12.5), '12.5');
    assert.equal(esc(false), 'false');
    assert.equal(esc(['<a>', 1]), '&lt;a&gt;,1');
    assert.equal(esc({ toString: () => '<i>' }), '&lt;i&gt;');
});

test('esc conserve le texte ordinaire, accents et emojis compris', () => {
    assert.equal(esc('Éclairage public 🛰️ — Ville'), 'Éclairage public 🛰️ — Ville');
});

test('escAttr échappe aussi les guillemets doubles', () => {
    assert.equal(escAttr('x" onerror="alert(1)'), 'x&quot; onerror=&quot;alert(1)');
    assert.equal(escAttr('<b>&</b>'), '&lt;b&gt;&amp;&lt;/b&gt;');
    assert.equal(escAttr(null), '');
});

test('escAttr : une valeur piégée ne sort pas de son attribut', () => {
    const html = '<span title="' + escAttr('"><script>alert(1)</script>') + '">';
    assert.equal(html, '<span title="&quot;&gt;&lt;script&gt;alert(1)&lt;/script&gt;">');
    assert.equal((html.match(/"/g) || []).length, 2);
});

test('urlSure accepte les URL http et https (casse indifférente)', () => {
    for (const url of ['https://exemple.fr/logo.png', 'http://exemple.fr', 'HTTPS://EXEMPLE.FR/x',
        'https://exemple.fr/chemin?a=1&b="2"']) {
        assert.equal(urlSure(url), url);
    }
});

test('urlSure refuse javascript:, data: et vbscript:', () => {
    for (const url of [
        'javascript:alert(1)', 'JavaScript:alert(document.cookie)', 'JAVASCRIPT:void(0)',
        ' javascript:alert(1)', '\tjavascript:alert(1)', 'java\nscript:alert(1)',
        'javascript://exemple.fr/%0aalert(1)',
        'data:text/html;base64,PHNjcmlwdD5hbGVydCgxKTwvc2NyaXB0Pg==',
        'data:image/svg+xml,<svg onload=alert(1)>', 'DATA:text/html,x',
        'vbscript:msgbox(1)', 'VBScript:msgbox(1)',
    ]) {
        assert.equal(urlSure(url), '', url);
    }
});

test('urlSure refuse les URL relatives, sans schéma ou malformées', () => {
    for (const url of ['//exemple.fr/x', '/relatif', 'exemple.fr', 'ftp://exemple.fr',
        'https:/exemple.fr', 'https:exemple.fr', 'xhttps://exemple.fr', 'file:///etc/passwd',
        '', null, undefined, 0]) {
        assert.equal(urlSure(url), '', String(url));
    }
});

test('urlSure puis escAttr : une URL https piégée reste dans son attribut', () => {
    const url = 'https://exemple.fr/" onmouseover="alert(1)';
    const html = '<a href="' + escAttr(urlSure(url)) + '">';
    assert.equal(html, '<a href="https://exemple.fr/&quot; onmouseover=&quot;alert(1)">');
});
