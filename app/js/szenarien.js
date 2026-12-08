// Playoff-Szenarien der letzten Woche der Regular Season (teams.json › szenarien) für Liga › Playoff-Chancen und die Team-Seite.
// Python rechnet alles (powerranking.szenarien: alle Ausgänge der Woche exakt abgezählt, ohne Unentschieden); die App setzt
// daraus nur Sätze zusammen. Je Team und Ziel (Playoffs, Divisionssieg, Seed 1) und je Zweig (mit Sieg / mit Niederlage):
// Status ja, nein oder offen; bei offen „wege“ (dann sicher) und „punkte“ (dann entscheiden die Punkte, gelesen nach den
// wegen) als ODER-Liste von UND-Listen [Sieger, Verlierer] der übrigen Spiele, [] = in jedem Fall; „gegen“ = Teams gleicher
// Bilanz, an deren PF-Vergleich das Ziel hängt, mit dem PF-Abstand vor der Woche (+ = vorn).
let U, S, h;
export const init = c => { U = c.ui; S = U.S; h = U.h; };

const ZIELE = [['playoff', 'Playoffs'], ['division', 'Divisionssieg'], ['seed1', 'Seed 1']];
const RAUS = {playoff: 'raus', division: 'nicht möglich', seed1: 'nicht möglich'};       // Zweig ohne Chance
const SONST = {playoff: 'sonst raus', division: 'sonst nicht', seed1: 'sonst nicht'};    // nach den Bedingungen
const ZAHL = {2: 'zwei', 3: 'drei', 4: 'vier'};
const PLURAL = {verliert: 'verlieren', gewinnt: 'gewinnen'};

// „A, B und C“ bzw. „A, B oder C“
const liste = (xs, w = 'und') => xs.length < 2 ? xs.join('') : `${xs.slice(0, -1).join(', ')} ${w} ${xs.at(-1)}`;
const binom = (n, k) => Math.round(Array.from({length: k}, (_, i) => (n - i) / (i + 1)).reduce((a, b) => a * b, 1));
export const eintrag = tid => S.szen?.teams?.find(x => x.team_id === tid) ?? null;

// Ein Ausgang aus Sicht des Teams: „X verliert“, wenn der Verlierer für das Ziel zählt (dieselbe Division, bei Seed 1 jedes
// Team) oder der Sieger nicht; sonst „X gewinnt“. Ohne Unentschieden meinen beide Formen dasselbe Spiel und denselben Ausgang.
const form = ([w, l], zaehlt) => zaehlt(l) || !zaehlt(w) ? {t: l, v: 'verliert'} : {t: w, v: 'gewinnt'};

// UND-Liste: Subjekte mit gleichem Verb zusammen („SAM und GLS verlieren und CRN gewinnt“)
function und(fs) {
  const teile = [];
  for (const v of ['verliert', 'gewinnt']) {
    const ts = fs.filter(f => f.v === v).map(f => U.kz(f.t));
    if (ts.length) teile.push(`${liste(ts)} ${ts.length > 1 ? PLURAL[v] : v}`);
  }
  return teile.join(' und ');
}

// ODER-Liste als Nebensatz: „wenn SAM oder GLS verliert“, „wenn mindestens zwei von SAM, CRN und GLS verlieren“ (genau alle
// k-Teilmengen einer Menge von Verlierern), sonst je Alternative ein eigenes „wenn“, damit „und“ und „oder“ eindeutig bleiben
function wenn(dnf, zaehlt) {
  const fs = dnf.map(c => c.map(l => form(l, zaehlt)));
  if (fs.every(c => c.length === 1)) {
    if (new Set(fs.map(c => c[0].v)).size === 1) return `wenn ${liste(fs.map(c => U.kz(c[0].t)), 'oder')} ${fs[0][0].v}`;
    return `wenn ${liste(fs.map(und), 'oder')}`;
  }
  const k = fs[0].length, alle = [...new Set(fs.flat().map(f => f.t))];
  if (fs.length > 1 && ZAHL[k] && k < alle.length && fs.length === binom(alle.length, k)
      && fs.every(c => c.length === k && c.every(f => f.v === 'verliert')))
    return `wenn mindestens ${ZAHL[k]} von ${liste(alle.map(U.kz))} verlieren`;
  return fs.map(c => 'wenn ' + und(c)).join(', oder ');
}

const gegen = g => g?.length ? ' gegen ' + liste(g.map(x => `${U.kz(x.team_id)} (${U.sgn(x.abstand)})`), 'bzw.') : '';

// Text eines Zweigs (mit Sieg / mit Niederlage) für ein Ziel
export function zweig(it, z, zaehlt) {
  if (!it || it.status === 'nein') return RAUS[z];
  if (it.status === 'ja') return 'sicher';
  const wege = it.wege || [], pk = it.punkte || [];
  const immer = pk.length === 1 && !pk[0].length;          // die Punkte entscheiden in jedem übrigen Fall: kein „sonst raus“
  const teile = [];
  if (wege.length) teile.push('sicher, ' + wenn(wege, zaehlt));
  if (immer) teile.push((wege.length ? 'sonst entscheiden die Punkte' : 'die Punkte entscheiden') + gegen(it.gegen));
  else if (pk.length) teile.push(`${wege.length ? 'sonst, ' : ''}${wenn(pk, zaehlt)}, entscheiden die Punkte${gegen(it.gegen)}`);
  if (!immer) teile.push(SONST[z]);
  return teile.join('; ');
}

// Mögliche Seeds aufsteigend, 0 = draußen: „Seed 1–3 oder raus“
export function seeds(xs) {
  const n = (xs || []).filter(x => x > 0), teile = [];
  for (let i = 0; i < n.length;) {
    let j = i;
    while (j + 1 < n.length && n[j + 1] === n[j] + 1) j++;
    teile.push(j > i ? `${n[i]}–${n[j]}` : String(n[i]));
    i = j + 1;
  }
  if ((xs || []).includes(0)) teile.push('raus');
  return teile.length ? (n.length ? 'Seed ' : '') + liste(teile, 'oder') : '–';
}

// Block eines Teams: je Ziel eine Zeile (Divisionssieg und Seed 1 nur, solange möglich), dazu die möglichen Seeds.
// kopf: false auf der Team-Seite (dort steht der Name schon darüber)
export function block(t, kopf = true) {
  const e = eintrag(t.team_id);
  if (!e) return null;
  const zaehlt = z => z === 'seed1' ? () => true : x => U.team(x)?.division === t.division;
  const zeilen = [];
  for (const [z, name] of ZIELE) {
    const s = e.ziele[z];
    if (z !== 'playoff' && s === 'nein') continue;
    const k = h('b', null, name + ': ');
    if (s !== 'offen') {
      zeilen.push(h('li', null, k, s === 'ja' ? 'sicher' : 'nicht mehr möglich'));
      continue;
    }
    const a = zweig(e.sieg[z], z, zaehlt(z)), b = zweig(e.niederlage[z], z, zaehlt(z));
    zeilen.push([e.sieg[z].status, e.niederlage[z].status].includes('offen')
      ? h('li', null, k, h('ul', null, h('li', null, 'mit Sieg: ', a), h('li', null, 'mit Niederlage: ', b)))
      : h('li', null, k, `mit Sieg ${a}, mit Niederlage ${b}`));
  }
  if (e.ziele.playoff !== 'nein') {
    const a = seeds(e.sieg.seeds), b = seeds(e.niederlage.seeds);
    zeilen.push(h('li', null, h('b', null, 'Mögliche Seeds: '), a === b ? a : `mit Sieg ${a}, mit Niederlage ${b}`));
  }
  const opp = U.team(e.gegner);
  return h('section', {class: 'szt' + (t.team_id === U.meinTeam() ? ' me' : ''), 'aria-label': kopf ? t.name : null},
    kopf ? h('h4', null, h('a', {href: '#team/' + t.team_id}, t.name),
      h('span', {class: 'note'}, `${U.rec(t)} · W${S.szen.woche} ${e.heim ? 'gegen' : 'bei'} ${opp?.kuerzel ?? '–'}`)) : null,
    h('ul', null, zeilen));
}

// Hinweis zur Lesart (unter der Überschrift, in der Ansicht und auf der Team-Seite gleich)
export const lesart = () => h('p', {class: 'note'}, 'Alle Ausgänge der Woche exakt abgezählt (ohne Unentschieden). Bei gleicher Bilanz ',
  'entscheiden die Punkte (PF), in Klammern der Abstand vor der Woche (+ = vorn). „Sicher“ und „möglich“ heißen rechnerisch – ',
  'wie wahrscheinlich, zeigt die Simulation mit Sieg und mit Niederlage. ', U.ib('szenarien', ''));

// Abschnitt unter Liga › Playoff-Chancen: alle Teams, nach Division und Platz in der Division
export function abschnitt() {
  const sz = S.szen;
  if (!sz) return null;
  const spiele = sz.spiele.map(g => `${U.kz(g.home)} – ${U.kz(g.away)}`).join(' · ');
  const divs = Object.entries(S.meta.divisions || {});
  const gitter = ts => h('div', {class: 'szg'}, ts.map(t => block(t)));
  return h('section', {class: 'blk', 'aria-labelledby': 'sz-h'},
    h('h2', {id: 'sz-h'}, `Szenarien W${sz.woche}`),
    h('p', {class: 'note'}, `Letzte Woche der Regular Season: ${spiele}.`), lesart(),
    divs.length ? divs.map(([d, name]) => h('div', null, h('h3', null, name),
      gitter(U.sortRows(S.teams.filter(t => String(t.division) === d), t => t.rang_division, 1))))
      : gitter(U.sortRows(S.teams, t => t.rang, 1)));
}
