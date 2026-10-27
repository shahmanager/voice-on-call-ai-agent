// Faculty presentation deck. Numbers mirror results/results.md and results/sdqa_results.md (3 seeds).
// Run: PPTX_SKILL=<pptx skill dir> node build_deck.js <out.pptx> <figdir>
const pptxgen = require("pptxgenjs");
const { applyTheme } = require(process.env.PPTX_SKILL + "/scripts/apply_theme.js");
const out = process.argv[2];
const figDir = process.argv[3];

const THEME = {
  name: "Spoken Retrieval",
  headFontFace: "Cambria", bodyFontFace: "Calibri",
  colors: {
    dk1: "1B2333", lt1: "FFFFFF", dk2: "16324F", lt2: "EEF3F7",
    accent1: "16324F", accent2: "E4572E", accent3: "17A398", accent4: "F2A541",
    accent5: "6B7A8F", accent6: "9DB4C0", hlink: "1F6FB2", folHlink: "6B4E9B",
  },
};
const HEX = { navy: "16324F", coral: "E4572E", teal: "17A398", amber: "F2A541", slate: "6B7A8F", grid: "D9E1E8" };

const pres = new pptxgen();
pres.layout = "LAYOUT_16x9"; // 10 x 5.625 in
pres.theme = { headFontFace: THEME.headFontFace, bodyFontFace: THEME.bodyFontFace };
pres.title = "Does the Reranker Hear You?";
const C = pres.SchemeColor;

pres.defineSlideMaster({
  title: "TITLE_DARK", background: { color: C.text2 },
  objects: [
    { placeholder: { options: { name: "title", type: "title", x: 0.6, y: 1.3, w: 8.8, h: 1.7, fontSize: 34, bold: true, color: C.background1, valign: "bottom" }, text: "" } },
    { placeholder: { options: { name: "body", type: "body", x: 0.6, y: 3.15, w: 8.8, h: 1.6, fontSize: 16, color: C.background2, valign: "top" }, text: "" } },
  ],
});
pres.defineSlideMaster({
  title: "CONTENT", background: { color: C.background1 },
  objects: [
    { placeholder: { options: { name: "title", type: "title", x: 0.5, y: 0.28, w: 9.0, h: 0.75, fontSize: 28, bold: true, color: C.text2, valign: "middle" }, text: "" } },
  ],
  slideNumber: { x: 9.2, y: 5.2, w: 0.5, h: 0.3, fontSize: 10, color: C.accent5 },
});

let secTitle = "";
const section = (title) => { pres.addSection({ title }); secTitle = title; };
// "In simple words" strip at the bottom of each content slide: one or two plain sentences the
// presenter can read aloud and then explain in their own words.
const SIMPLE = {
  "Voice agents search with what they heard":
    "The voice robot searches using the words it heard. If it mishears a key word, every later step works with the wrong word.",
  "Four research questions":
    "We measure how much speech mistakes hurt search, test four ways to train the reranker, check its speed, and test real accents.",
  "What prior work covers, and the gap":
    "Others studied speech errors or typing mistakes, but nobody trained a reranker to handle speech mistakes. That is our gap.",
  "Data: three domains, two audio channels, five accents":
    "A computer read 1,270 questions aloud in five accents; Whisper wrote down what it heard from a clear mic and a noisy phone line.",
  "Fine-tuning design: a controlled experiment":
    "Same reranker, trained four ways. Only the training method changes, so any difference in results comes from the method.",
  "Result 1: speech hurts every pipeline":
    "Search quality is scored from 0 to 1 (nDCG@10). The reranker raises the score, but spoken questions still lose 24–58% on a phone line.",
  "Result 2: distillation avoids the fine-tuning damage":
    "Training on typed questions made the reranker worse with speech. The teacher method (distillation) caused no damage.",
  "Phone-line questions: search quality per dataset":
    "Medical scores fell from 0.157 to 0.12 with labelled training, because many correct answers were never labelled. Distillation kept 0.156.",
  "Result 3: reranking depth must fit the voice turn":
    "A voice reply has about 1 second. Reranking 25 passages on a normal computer takes 1.1 s, so rerank fewer or use a GPU.",
  "Part 2 data: real speakers, 11 English dialects":
    "Next we tested real people: 747 questions read aloud in 11 English accents, including North and South Indian English.",
  "Result 4: Indian-English speakers lose the most":
    "Real speech costs 11% on average and 17% for Indian English. For Indian speakers, the Indian recogniser did worse than the US one.",
  "Result 5: the first stage matters most":
    "Giving the reranker a better shortlist (hybrid search) helped far more (+9 points) than changing the reranker (under 0.5 points).",
  "Result 6: on a modern reranker, distillation wins":
    "On a model 10 times bigger, typed-only training hurt again, and the teacher method clearly won: better in 7 of 9 tests, never worse.",
  "Result 7: content words break retrieval":
    "Misheard names, nouns and numbers cause the damage; small words like 'the' do not. Half the time the right answer never reaches the reranker.",
  "Result 8: final tests on new real speech":
    "On new data: hybrid search confirmed, a bigger teacher helped even the small model, but training on real voices did not help.",
  "What this means for building voice agents":
    "Fix the speech recogniser and the search first, train the reranker with the teacher method, and test with your real users.",
  "Limitations and next steps":
    "Five of our six planned predictions held. Next: use several speech guesses, more real voices, and put this in our voice agent.",
};

const slide = (master, title) => {
  const s = pres.addSlide({ masterName: master, sectionTitle: secTitle });
  if (title) s.addText(title, { placeholder: "title" });
  if (SIMPLE[title]) {
    s.addShape(pres.shapes.ROUNDED_RECTANGLE, { x: 0.4, y: 5.1, w: 8.65, h: 0.42, rectRadius: 0.06,
      fill: { color: "EAF4F2" }, line: { color: "EAF4F2" }, objectName: "simple-words" });
    s.addText([{ text: "In simple words: ", options: { bold: true, color: "17A398" } }, { text: SIMPLE[title], options: { color: "1B2333" } }],
      { isTextBox: true, x: 0.5, y: 5.1, w: 8.45, h: 0.42, fontSize: 10.5, valign: "middle", margin: 0 });
  }
  return s;
};
const txt = (s, text, o) => s.addText(text, { isTextBox: true, fontSize: 14, color: C.text1, valign: "top", margin: 0, ...o });
const card = (s, x, y, w, h, fill, name) => s.addShape(pres.shapes.ROUNDED_RECTANGLE, { x, y, w, h, rectRadius: 0.08, fill: { color: fill }, line: { color: fill }, objectName: name });
const dot = (s, x, y, d, fill, label, name) => {
  s.addShape(pres.shapes.OVAL, { x, y, w: d, h: d, fill: { color: fill }, line: { color: fill }, objectName: name });
  s.addText(label, { isTextBox: true, x, y, w: d, h: d, align: "center", valign: "middle", fontSize: 16, bold: true, color: C.background1, margin: 0 });
};

// ---------------------------------------------------------------- 1. title
section("Introduction");
{
  const s = slide("TITLE_DARK");
  s.addText("Does the Reranker Hear You?", { placeholder: "title" });
  s.addText([
    { text: "Robustness of neural retrieval to spoken queries — synthetic and real accented speech — and noise-aware training of cross-encoder rerankers for voice agents", options: { breakLine: true } },
    { text: " ", options: { breakLine: true, fontSize: 8 } },
    { text: "Arya Shah (B112)  ·  Teerth Shah (B113)  ·  Urja Singhi (B144)  ·  DL (702AI0C008) + NLP (702AI0C009)  ·  MPSTME, NMIMS", options: { fontSize: 12 } },
  ], { placeholder: "body" });
  s.addNotes("Our project asks a simple question: voice agents search their knowledge base with a speech-recognition transcript, not with what the caller said. How much does that hurt retrieval, and can we train the reranker to cope?");
}

// ---------------------------------------------------------------- 2. problem
{
  const s = slide("CONTENT", "Voice agents search with what they heard");
  const steps = [["Caller", "speaks"], ["Speech-to-text", "Whisper"], ["Transcript", "may be wrong"], ["Search", "BM25 top-25"], ["Reranker", "cross-encoder"], ["Answer", "read aloud"]];
  steps.forEach(([a, b], i) => {
    const x = 0.5 + i * 1.53, hot = i === 2;
    card(s, x, 1.35, 1.32, 1.0, hot ? HEX.coral : "EEF3F7", `step-${i}`);
    txt(s, [{ text: a, options: { bold: true, breakLine: true } }, { text: b, options: { fontSize: 11 } }],
      { x: x + 0.05, y: 1.43, w: 1.22, h: 0.85, align: "center", valign: "middle", color: hot ? C.background1 : C.text2 });
    if (i < steps.length - 1) s.addShape(pres.shapes.RIGHT_TRIANGLE, { x: x + 1.36, y: 1.75, w: 0.13, h: 0.2, rotate: 90, fill: { color: HEX.slate }, line: { color: HEX.slate }, objectName: `arrow-${i}` });
  });
  txt(s, "Real transcripts from our telephone condition", { x: 0.5, y: 2.75, w: 9, h: 0.35, fontSize: 14, bold: true, color: C.text2 });
  const ex = [["\"prunes\"", "\"I'm going to go to the bathroom.\""], ["\"kohlrabi\"", "\"Cole Robbie\""], ["\"obtain stock quotes\"", "\"attain top flow\""]];
  ex.forEach(([said, heard], i) => {
    card(s, 0.5 + i * 3.05, 3.15, 2.85, 1.25, "F7F9FB", `ex-${i}`);
    txt(s, [{ text: "Said: ", options: { bold: true } }, { text: said, options: { breakLine: true } },
      { text: "Heard: ", options: { bold: true, color: HEX.coral } }, { text: heard, options: { color: HEX.coral } }],
      { x: 0.65 + i * 3.05, y: 3.28, w: 2.6, h: 1.05, fontSize: 13 });
  });
  txt(s, "Once a key word is lost, no later stage can recover it.", { x: 0.5, y: 4.6, w: 9, h: 0.4, fontSize: 14, italic: true, color: C.accent5 });
  s.addNotes("Errors enter at the transcript. The reranker only ever sees the transcript. Whisper sometimes invents whole sentences on very short noisy clips, like 'prunes' becoming 'I'm going to go to the bathroom'.");
}

// ---------------------------------------------------------------- 3. RQs
{
  const s = slide("CONTENT", "Four research questions");
  const qs = [
    ["1", "How much do spoken queries hurt retrieval?", "BM25, dense, hybrid and reranked pipelines; clean microphone vs telephone line", HEX.navy],
    ["2", "Can training make the reranker robust?", "Clean vs transcript vs mixed fine-tuning, and label-free consistency distillation", HEX.coral],
    ["3", "What does reranking cost in time?", "Depth and model size vs latency within a live voice turn", HEX.teal],
    ["4", "Does it hold for real voices and accents?", "Real speakers of 11 English dialects, including North and South Indian English", HEX.amber],
  ];
  qs.forEach(([n, q, d, col], i) => {
    const y = 1.2 + i * 0.98;
    dot(s, 0.6, y + 0.08, 0.55, col, n, `rq-dot-${i}`);
    txt(s, q, { x: 1.4, y: y, w: 8.1, h: 0.38, fontSize: 17, bold: true, color: C.text2 });
    txt(s, d, { x: 1.4, y: y + 0.4, w: 8.1, h: 0.35, fontSize: 13, color: C.accent5 });
  });
}

// ---------------------------------------------------------------- 4. related work
{
  const s = slide("CONTENT", "What prior work covers, and the gap");
  const cols = [
    ["Speech errors in retrieval", "Sidiropoulos et al., CIKM 2022", "Noise-aware training fixes dense retrievers. Rerankers explicitly not studied."],
    ["Spoken-query benchmark", "SQuTR, 2026", "37k noisy spoken queries, many embedding models. No reranker, no training."],
    ["Robust rerankers", "Zhuang & Zuccon, EMNLP 2021", "Typo-aware training for BERT rerankers. Typos, not speech errors."],
  ];
  cols.forEach(([h, src, body], i) => {
    const x = 0.5 + i * 3.05;
    card(s, x, 1.25, 2.85, 2.2, "EEF3F7", `rw-${i}`);
    txt(s, h, { x: x + 0.18, y: 1.4, w: 2.5, h: 0.4, fontSize: 15, bold: true, color: C.text2 });
    txt(s, src, { x: x + 0.18, y: 1.8, w: 2.5, h: 0.3, fontSize: 11, italic: true, color: C.accent5 });
    txt(s, body, { x: x + 0.18, y: 2.15, w: 2.5, h: 1.2, fontSize: 13 });
  });
  card(s, 0.5, 3.7, 9.0, 1.3, HEX.navy, "gap-box");
  txt(s, [{ text: "Gap (to our knowledge): ", options: { bold: true } },
    { text: "no study has fine-tuned a cross-encoder reranker on speech transcripts, separated that from ordinary domain adaptation, tried label-free consistency distillation for rerankers, or tested rerankers on telephone and real dialectal speech." }],
    { x: 0.75, y: 3.85, w: 8.5, h: 1.05, fontSize: 15, color: C.background1, valign: "middle" });
}

// ---------------------------------------------------------------- 5. data
section("Method");
{
  const s = slide("CONTENT", "Data: three domains, two audio channels, five accents");
  const ds = [["SciFact", "Science", "5,183 docs · 300 queries", "12 words / query"], ["NFCorpus", "Nutrition & medical", "3,633 docs · 323 queries", "2 words / query"], ["FiQA", "Personal finance", "57,638 docs · 648 queries", "10 words / query"]];
  ds.forEach(([n, d, a, b], i) => {
    const y = 1.25 + i * 1.12;
    card(s, 0.5, y, 4.3, 0.95, "EEF3F7", `ds-${i}`);
    txt(s, [{ text: n + "  ", options: { bold: true, fontSize: 16, color: HEX.navy } }, { text: d, options: { fontSize: 13, color: HEX.slate, breakLine: true } },
      { text: `${a}  ·  ${b}`, options: { fontSize: 12 } }], { x: 0.7, y: y + 0.12, w: 4.0, h: 0.75 });
  });
  txt(s, "Each test query is turned into speech", { x: 5.2, y: 1.25, w: 4.3, h: 0.35, fontSize: 15, bold: true, color: C.text2 });
  txt(s, [
    { text: "Text-to-speech in 5 accents: Indian, American, British, Australian, Irish", options: { bullet: { indent: 14 }, breakLine: true } },
    { text: "Whisper base.en transcribes the audio", options: { bullet: { indent: 14 }, breakLine: true } },
    { text: "Wideband: clean 16 kHz microphone", options: { bullet: { indent: 14 }, breakLine: true } },
    { text: "Telephone: 8 kHz, 300–3,400 Hz, µ-law codec, background babble at 10 dB", options: { bullet: { indent: 14 } } },
  ], { x: 5.2, y: 1.7, w: 4.3, h: 2.3, fontSize: 13, paraSpaceAfter: 6 });
  card(s, 5.2, 4.05, 4.3, 0.85, "FDECE7", "wer-box");
  txt(s, [{ text: "Word error rate, telephone: ", options: { bold: true } }, { text: "19% finance · 39% science · 94% medical (short queries)" }],
    { x: 5.35, y: 4.12, w: 4.0, h: 0.7, fontSize: 13, color: HEX.coral, valign: "middle" });
}

// ---------------------------------------------------------------- 6. fine-tuning design
{
  const s = slide("CONTENT", "Fine-tuning design: a controlled experiment");
  const vs = [["FT-clean", "control", "trains on the original text", HEX.navy], ["FT-noisy", "", "trains on the speech transcript", HEX.coral],
    ["FT-mixed", "", "50/50, re-drawn every epoch", HEX.teal], ["FT-distill", "Part 2, no labels", "copy the original model's clean-question scores", "6B4E9B"]];
  vs.forEach(([n, tag, d, col], i) => {
    const x = 0.5 + i * 2.27;
    card(s, x, 1.25, 2.1, 1.35, col, `var-${i}`);
    txt(s, [{ text: n, options: { bold: true, fontSize: 17, breakLine: true } }, { text: tag ? `(${tag})` : " ", options: { fontSize: 11, italic: true, breakLine: true } }, { text: d, options: { fontSize: 12 } }],
      { x: x + 0.14, y: 1.33, w: 1.85, h: 1.2, color: C.background1 });
  });
  txt(s, "Same queries, candidate passages, optimiser and budget — only the training signal differs", { x: 0.5, y: 2.75, w: 9, h: 0.35, fontSize: 14, italic: true, color: C.accent5 });
  txt(s, [
    { text: "Base: MiniLM-L6 cross-encoder (22.7M params)", options: { bullet: { indent: 14 }, breakLine: true } },
    { text: "1,184 train-split queries, 1 positive + 7 BM25 hard negatives", options: { bullet: { indent: 14 }, breakLine: true } },
    { text: "Loss: binary cross-entropy; distill: KL to the teacher", options: { bullet: { indent: 14 }, breakLine: true } },
    { text: "AdamW (lr 2e-5, wd 0.01)", options: { bullet: { indent: 14 }, breakLine: true } },
    { text: "10% warm-up + linear decay, grad clip 1.0, dropout 0.1", options: { bullet: { indent: 14 } } },
  ], { x: 0.5, y: 3.2, w: 4.35, h: 1.8, fontSize: 13, paraSpaceAfter: 4 });
  txt(s, [
    { text: "3 random seeds × 2 selection protocols (early stopping; fixed 3 epochs)", options: { bullet: { indent: 14 }, breakLine: true } },
    { text: "One accent held out of training entirely", options: { bullet: { indent: 14 }, breakLine: true } },
    { text: "Paired randomization tests, Holm correction", options: { bullet: { indent: 14 }, breakLine: true } },
    { text: "Kaggle Tesla T4: ~5 min / run (distill ~9 min)", options: { bullet: { indent: 14 } } },
  ], { x: 5.2, y: 3.2, w: 4.3, h: 1.8, fontSize: 13, paraSpaceAfter: 4 });
}

// ---------------------------------------------------------------- 7. result 1
section("Results");
{
  const s = slide("CONTENT", "Result 1: speech hurts every pipeline");
  s.addChart(pres.charts.BAR, [
    { name: "SciFact", labels: ["BM25", "Dense", "Hybrid", "BM25 + reranker"], values: [31.4, 26.9, 24.5, 24.5] },
    { name: "NFCorpus", labels: ["BM25", "Dense", "Hybrid", "BM25 + reranker"], values: [58.1, 51.9, 52.5, 52.4] },
    { name: "FiQA", labels: ["BM25", "Dense", "Hybrid", "BM25 + reranker"], values: [24.8, 25.8, 24.1, 25.9] },
  ], {
    x: 0.4, y: 1.15, w: 5.9, h: 3.9, barDir: "col", barGrouping: "clustered",
    chartColors: [HEX.navy, HEX.coral, HEX.teal],
    showTitle: true, title: "nDCG@10 lost on telephone queries (%)", titleFontSize: 13, titleColor: HEX.navy, titleFontFace: "+mn-lt",
    showValue: true, dataLabelPosition: "outEnd", dataLabelFontSize: 9, dataLabelFormatCode: "0", dataLabelColor: "1B2333", dataLabelFontFace: "+mn-lt",
    showLegend: true, legendPos: "b", legendFontSize: 11, legendFontFace: "+mn-lt",
    catAxisLabelColor: "1B2333", valAxisLabelColor: "6B7A8F", catAxisLabelFontSize: 11, valAxisLabelFontSize: 10,
    catAxisLabelFontFace: "+mn-lt", valAxisLabelFontFace: "+mn-lt",
    valGridLine: { color: HEX.grid, size: 0.5 }, catGridLine: { style: "none" }, valAxisMaxVal: 70,
  });
  txt(s, "24–58%", { x: 6.6, y: 1.35, w: 3.0, h: 0.8, fontSize: 44, bold: true, color: HEX.coral, fontFace: "Cambria" });
  txt(s, "of retrieval quality lost over the telephone", { x: 6.6, y: 2.15, w: 3.0, h: 0.6, fontSize: 13, color: C.accent5 });
  txt(s, [
    { text: "Every pipeline drops by a similar share", options: { bullet: { indent: 14 }, breakLine: true } },
    { text: "The reranker only sees the broken transcript", options: { bullet: { indent: 14 }, breakLine: true } },
    { text: "Short medical queries are hit hardest", options: { bullet: { indent: 14 } } },
  ], { x: 6.6, y: 2.95, w: 3.0, h: 1.9, fontSize: 13, paraSpaceAfter: 6 });
  s.addNotes("Clean microphone losses are milder: 7 to 25 percent. Over the telephone every system loses a quarter to over half of its quality, and the reranker loses the same share as BM25.");
}

// ---------------------------------------------------------------- 8. result 2 chart
{
  const s = slide("CONTENT", "Result 2: distillation avoids the fine-tuning damage");
  s.addChart(pres.charts.BAR, [
    { name: "Original (zero-shot)", labels: ["Typed", "Spoken: mic", "Spoken: phone"], values: [0.436, 0.379, 0.297] },
    { name: "FT-clean", labels: ["Typed", "Spoken: mic", "Spoken: phone"], values: [0.426, 0.361, 0.275] },
    { name: "FT-noisy", labels: ["Typed", "Spoken: mic", "Spoken: phone"], values: [0.433, 0.371, 0.288] },
    { name: "FT-mixed", labels: ["Typed", "Spoken: mic", "Spoken: phone"], values: [0.431, 0.370, 0.287] },
    { name: "FT-distill", labels: ["Typed", "Spoken: mic", "Spoken: phone"], values: [0.440, 0.382, 0.300] },
  ], {
    x: 0.4, y: 1.15, w: 6.0, h: 3.9, barDir: "col", barGrouping: "clustered",
    chartColors: [HEX.slate, HEX.navy, HEX.coral, HEX.teal, "6B4E9B"],
    showTitle: true, title: "Search quality (nDCG@10, 0 to 1, higher is better), avg. of 3 datasets × 3 seeds", titleFontSize: 13, titleColor: HEX.navy, titleFontFace: "+mn-lt",
    showValue: true, dataLabelPosition: "outEnd", dataLabelFontSize: 7, dataLabelFormatCode: "0.000", dataLabelColor: "1B2333", dataLabelFontFace: "+mn-lt",
    showLegend: true, legendPos: "b", legendFontSize: 10, legendFontFace: "+mn-lt",
    catAxisLabelColor: "1B2333", valAxisLabelColor: "6B7A8F", catAxisLabelFontSize: 11, valAxisLabelFontSize: 10,
    catAxisLabelFontFace: "+mn-lt", valAxisLabelFontFace: "+mn-lt",
    valGridLine: { color: HEX.grid, size: 0.5 }, catGridLine: { style: "none" }, valAxisMinVal: 0.2, valAxisMaxVal: 0.46, valAxisLabelFormatCode: "0.00",
  });
  const take = [
    ["Clean fine-tuning makes it more fragile", "Typed→phone drop widens from 31.9% to 35.4%", HEX.navy],
    ["Transcripts repair part of that", "Noisy/mixed beat FT-clean over the phone in 5 of 6 cases, but stay below the original", HEX.coral],
    ["Distillation avoids the damage", "Best on average, never significantly worse than the original; gain over it is small", "6B4E9B"],
  ];
  take.forEach(([h, d, col], i) => {
    txt(s, [{ text: h, options: { bold: true, color: col, breakLine: true } }, { text: d, options: { fontSize: 12 } }],
      { x: 6.65, y: 1.25 + i * 1.25, w: 3.0, h: 1.15, fontSize: 14 });
  });
  s.addNotes("Protocol A numbers shown; the fixed-budget protocol gives the same ordering. Seed-to-seed standard deviation is mostly under 0.01 for the labelled variants and at most 0.002 for distillation.");
}

// ---------------------------------------------------------------- 9. result 2 table
{
  const s = slide("CONTENT", "Phone-line questions: search quality per dataset");
  const hdr = (t) => ({ text: t, options: { bold: true, color: "FFFFFF", fill: { color: HEX.navy }, align: "center" } });
  const cell = (t, o = {}) => ({ text: t, options: { align: "center", ...o } });
  const rows = [
    [hdr("Reranker"), hdr("SciFact"), hdr("NFCorpus"), hdr("FiQA")],
    [cell("Original (zero-shot)", { align: "left", bold: true }), cell("0.509"), cell("0.157"), cell("0.226")],
    [cell("FT-clean (control)", { align: "left" }), cell("0.487 ± 0.012"), cell("0.120 ± 0.001"), cell("0.205 ± 0.010")],
    [cell("FT-noisy", { align: "left" }), cell("0.504 ‡"), cell("0.124 ‡"), cell("0.210 ‡")],
    [cell("FT-mixed", { align: "left" }), cell("0.503 ‡"), cell("0.125 ‡"), cell("0.211 ‡")],
    [cell("FT-distill", { align: "left", bold: true, color: "6B4E9B" }), cell("0.515 ± 0.002", { color: "6B4E9B" }), cell("0.156 ‡", { color: "6B4E9B" }), cell("0.227 ‡", { color: "6B4E9B" })],
  ];
  s.addTable(rows, { x: 0.5, y: 1.3, w: 9.0, colW: [2.7, 2.1, 2.1, 2.1], fontSize: 14, fontFace: "Calibri", color: "1B2333",
    border: { type: "solid", pt: 0.5, color: "C9D3DC" }, rowH: 0.42, fill: { color: "FFFFFF" } });
  txt(s, "Values: nDCG@10 (0–1, higher is better), fixed-budget protocol, mean over seeds 0–2.  ‡ significantly better than FT-clean (paired randomization test, Holm-corrected, p < 0.05)",
    { x: 0.5, y: 3.9, w: 9.0, h: 0.45, fontSize: 11, color: C.accent5 });
  card(s, 0.5, 4.4, 9.0, 0.65, "FDECE7", "nf-note");
  txt(s, "NFCorpus is hurt by every labelled model (incomplete judgments turn relevant documents into \"negatives\"); label-free distillation is not.",
    { x: 0.7, y: 4.45, w: 8.6, h: 0.55, fontSize: 13, color: HEX.coral, valign: "middle" });
}

// ---------------------------------------------------------------- 10. latency
{
  const s = slide("CONTENT", "Result 3: reranking depth must fit the voice turn");
  const stats = [["1.1 s", "CPU, top-25 reranked", HEX.coral], ["0.4 s", "CPU, top-10 reranked", HEX.amber], ["80 ms", "GPU (T4), top-25", HEX.teal]];
  stats.forEach(([v, l, col], i) => {
    const x = 0.5 + i * 3.05;
    card(s, x, 1.3, 2.85, 1.55, "F7F9FB", `stat-${i}`);
    txt(s, v, { x: x + 0.2, y: 1.42, w: 2.45, h: 0.8, fontSize: 40, bold: true, color: col, fontFace: "Cambria", align: "center" });
    txt(s, l, { x: x + 0.2, y: 2.25, w: 2.45, h: 0.4, fontSize: 13, color: C.accent5, align: "center" });
  });
  txt(s, [
    { text: "A voice reply has roughly a one-second budget; reranking 25 passages on CPU uses all of it", options: { bullet: { indent: 14 }, breakLine: true } },
    { text: "Top-10 keeps roughly half or more of the quality gain at about a third of the cost", options: { bullet: { indent: 14 }, breakLine: true } },
    { text: "A 12-layer reranker helps only on science (p = 0.013); 512 vs 256 input tokens changes nothing", options: { bullet: { indent: 14 } } },
  ], { x: 0.5, y: 3.2, w: 9.0, h: 1.8, fontSize: 14, paraSpaceAfter: 6 });
  s.addNotes("Latency was measured on Kaggle hardware: a 4-thread x86 CPU and a Tesla T4 GPU, median over 40 queries per dataset, warm model.");
}

// ---------------------------------------------------------------- Part 2: real speech
section("Part 2: real speech");
{
  const s = slide("CONTENT", "Part 2 data: real speakers, 11 English dialects");
  const nums = [["747", "Wikipedia questions\n(SD-QA / TyDi-QA)"], ["46,185", "passages from\n929 articles"], ["11", "dialects, incl. India-\nNorth and India-South"], ["21", "test conditions\n(dialect × ASR model)"]];
  nums.forEach(([v, l], i) => {
    const x = 0.5 + i * 2.27;
    card(s, x, 1.25, 2.1, 1.5, "F7F9FB", `p2-stat-${i}`);
    txt(s, v, { x: x + 0.1, y: 1.33, w: 1.9, h: 0.65, fontSize: 30, bold: true, color: HEX.navy, fontFace: "Cambria", align: "center" });
    txt(s, l, { x: x + 0.1, y: 2.0, w: 1.9, h: 0.65, fontSize: 12, color: C.accent5, align: "center" });
  });
  txt(s, [
    { text: "Every question read aloud by real people; Google ASR transcripts with a localised model (e.g. en-IN) and the en-US model", options: { bullet: { indent: 14 }, breakLine: true } },
    { text: "We turned SD-QA into a passage-retrieval benchmark: TyDi annotators' passages are the correct answers", options: { bullet: { indent: 14 }, breakLine: true } },
    { text: "Test only: all fine-tuned rerankers were trained on BEIR, so this measures transfer to real voices", options: { bullet: { indent: 14 }, breakLine: true } },
    { text: "Kaggle T4: 10 rerankers × 22 conditions; Part 2 took ~4.6 GPU-hours (2 parallel jobs)", options: { bullet: { indent: 14 } } },
  ], { x: 0.5, y: 3.0, w: 9.0, h: 2.0, fontSize: 14, paraSpaceAfter: 6 });
  s.addNotes("SD-QA was published at EMNLP Findings 2021. Word error rates range from 4% for US speakers to 18% for Kenyan speakers with the US model; Indian speakers are at 10 to 18%.");
}
{
  const s = slide("CONTENT", "Result 4: Indian-English speakers lose the most");
  s.addImage({ path: `${figDir}/fig4_sdqa_dialects.png`, x: 0.3, y: 1.15, w: 6.3, h: 2.47 });
  txt(s, "Bars: production pipeline (BM25 → reranker) per dialect. Dashed line: typed questions.", { x: 0.3, y: 3.65, w: 6.3, h: 0.3, fontSize: 10, color: C.accent5 });
  const st = [["−11%", "average loss on real speech"], ["−17%", "Indian English (4 conditions)"], ["−22%", "India-South with en-IN ASR — worst"]];
  st.forEach(([v, l], i) => {
    txt(s, v, { x: 6.85, y: 1.2 + i * 0.95, w: 1.3, h: 0.6, fontSize: 26, bold: true, color: HEX.coral, fontFace: "Cambria" });
    txt(s, l, { x: 8.1, y: 1.25 + i * 0.95, w: 1.6, h: 0.75, fontSize: 12, color: C.text1 });
  });
  card(s, 0.3, 4.1, 9.4, 0.95, "FDECE7", "asr-note");
  txt(s, [{ text: "The ASR model matters: ", options: { bold: true } },
    { text: "a localised recogniser helps UK, Australian, Nigerian, Kenyan and NZ speakers significantly — but for Indian speakers the en-IN model is significantly worse than en-US (−0.020 and −0.026 nDCG@10)." }],
    { x: 0.5, y: 4.15, w: 9.0, h: 0.85, fontSize: 13, color: HEX.coral, valign: "middle" });
  s.addNotes("The en-IN model has a higher word error rate on these Indian recordings than the US model: 13% vs 10% for North, 18% vs 12% for South. So for Indian callers, pick the ASR model by measured accuracy, not by locale name.");
}
{
  const s = slide("CONTENT", "Result 5: the first stage matters most");
  const L = ["Typed", "All real speech", "Indian English", "Indian, en-IN ASR"];
  s.addChart(pres.charts.BAR, [
    { name: "BM25 → reranker (production)", labels: L, values: [0.581, 0.516, 0.483, 0.472] },
    { name: "Dense only", labels: L, values: [0.615, 0.537, 0.505, 0.478] },
    { name: "Hybrid → reranker", labels: L, values: [0.671, 0.607, 0.572, 0.552] },
    { name: "Hybrid → FT-distill", labels: L, values: [0.677, 0.611, 0.576, 0.557] },
  ], {
    x: 0.3, y: 1.15, w: 6.3, h: 3.9, barDir: "col", barGrouping: "clustered",
    chartColors: [HEX.slate, HEX.amber, HEX.navy, "6B4E9B"],
    showTitle: true, title: "nDCG@10 on SD-QA", titleFontSize: 13, titleColor: HEX.navy, titleFontFace: "+mn-lt",
    showValue: true, dataLabelPosition: "outEnd", dataLabelFontSize: 7, dataLabelFormatCode: "0.00", dataLabelColor: "1B2333", dataLabelFontFace: "+mn-lt",
    showLegend: true, legendPos: "b", legendFontSize: 9, legendFontFace: "+mn-lt",
    catAxisLabelColor: "1B2333", valAxisLabelColor: "6B7A8F", catAxisLabelFontSize: 10, valAxisLabelFontSize: 10,
    catAxisLabelFontFace: "+mn-lt", valAxisLabelFontFace: "+mn-lt",
    valGridLine: { color: HEX.grid, size: 0.5 }, catGridLine: { style: "none" }, valAxisMinVal: 0.4, valAxisMaxVal: 0.72, valAxisLabelFormatCode: "0.00",
  });
  txt(s, "0.516 → 0.607", { x: 6.85, y: 1.25, w: 2.9, h: 0.6, fontSize: 28, bold: true, color: HEX.navy, fontFace: "Cambria" });
  txt(s, "on real speech, just by reranking a hybrid (keyword + dense) list instead of a BM25 list", { x: 6.85, y: 1.85, w: 2.8, h: 0.8, fontSize: 12, color: C.accent5 });
  txt(s, [
    { text: "BM25 misses ~20% of answers in its top 100 on speech; dense misses ~10%", options: { bullet: { indent: 14 }, breakLine: true } },
    { text: "Fine-tuned rerankers move scores by ≤ 0.004", options: { bullet: { indent: 14 }, breakLine: true } },
    { text: "Distillation is best in every group, but not significant after correction", options: { bullet: { indent: 14 } } },
  ], { x: 6.85, y: 2.75, w: 2.85, h: 2.3, fontSize: 12, paraSpaceAfter: 6 });
  s.addNotes("Hybrid then reranker beats dense alone with p below 0.001. This first-stage comparison was exploratory, added after seeing the data, so we report it with uncorrected p-values. Distillation vs zero-shot: raw p 0.016 to 0.08; none survives Holm correction over seven comparisons.");
}

// ---------------------------------------------------------------- Part 3
section("Part 3: pre-registered follow-up");
{
  const s = slide("CONTENT", "Result 6: on a modern reranker, distillation wins");
  const L = ["Typed", "Spoken: mic", "Spoken: phone"];
  s.addChart(pres.charts.BAR, [
    { name: "Zero-shot", labels: L, values: [0.420, 0.365, 0.282] },
    { name: "FT-clean", labels: L, values: [0.421, 0.362, 0.271] },
    { name: "FT-noisy", labels: L, values: [0.413, 0.357, 0.271] },
    { name: "FT-distill", labels: L, values: [0.431, 0.376, 0.295] },
  ], {
    x: 0.3, y: 1.15, w: 6.2, h: 3.9, barDir: "col", barGrouping: "clustered",
    chartColors: [HEX.slate, HEX.navy, HEX.coral, "6B4E9B"],
    showTitle: true, title: "bge-reranker-base (278M), nDCG@10, 3 datasets × 3 seeds", titleFontSize: 12, titleColor: HEX.navy, titleFontFace: "+mn-lt",
    showValue: true, dataLabelPosition: "outEnd", dataLabelFontSize: 7, dataLabelFormatCode: "0.000", dataLabelColor: "1B2333", dataLabelFontFace: "+mn-lt",
    showLegend: true, legendPos: "b", legendFontSize: 10, legendFontFace: "+mn-lt",
    catAxisLabelColor: "1B2333", valAxisLabelColor: "6B7A8F", catAxisLabelFontSize: 11, valAxisLabelFontSize: 10,
    catAxisLabelFontFace: "+mn-lt", valAxisLabelFontFace: "+mn-lt",
    valGridLine: { color: HEX.grid, size: 0.5 }, catGridLine: { style: "none" }, valAxisMinVal: 0.2, valAxisMaxVal: 0.46, valAxisLabelFormatCode: "0.00",
  });
  const take = [
    ["Pre-registered first", "Tests fixed and committed before any run", HEX.slate],
    ["Clean fine-tuning: fragile again", "Phone loss widens by 2.8 points (95% CI 0.7–4.8)", HEX.navy],
    ["Distillation beats the original", "Significantly better in 7 of 9 settings, never worse", "6B4E9B"],
  ];
  take.forEach(([h, d, col], i) => {
    txt(s, [{ text: h, options: { bold: true, color: col, breakLine: true } }, { text: d, options: { fontSize: 12 } }],
      { x: 6.75, y: 1.25 + i * 1.25, w: 2.95, h: 1.15, fontSize: 14 });
  });
  s.addNotes("Same training data and settings as Part 1, now on a 278 million parameter reranker. A bigger zero-shot reranker, bge-reranker-v2-m3, lost as much to telephone speech as the small one: size alone does not protect.");
}
{
  const s = slide("CONTENT", "Result 7: content words break retrieval");
  s.addImage({ path: `${figDir}/fig7_word_errors.png`, x: 0.3, y: 1.15, w: 6.2, h: 2.81 });
  const st = [["−0.65", "nDCG@10 when all content words are misheard (SD-QA)"], ["≈ 0", "effect of misheard function words (the, of, is)"], ["~55%", "of failures: right passage never reaches the reranker"]];
  st.forEach(([v, l], i) => {
    txt(s, v, { x: 6.75, y: 1.2 + i * 1.0, w: 1.2, h: 0.6, fontSize: 24, bold: true, color: HEX.coral, fontFace: "Cambria" });
    txt(s, l, { x: 7.95, y: 1.22 + i * 1.0, w: 1.8, h: 0.85, fontSize: 11, color: C.text1 });
  });
  card(s, 0.3, 4.2, 9.4, 0.8, "FDECE7", "words-note");
  txt(s, [{ text: "Why it matters: ", options: { bold: true } }, { text: "a misheard name or number costs far more than a misheard \"the\". Fix the key words (better ASR, hybrid search), not the reranker." }],
    { x: 0.5, y: 4.25, w: 9.0, h: 0.7, fontSize: 13, color: HEX.coral, valign: "middle" });
  s.addNotes("We aligned every question with its transcript and tagged each word with spaCy. A misheard named entity alone costs 0.27 nDCG@10 on SD-QA. In about half of all failures the correct passage is not even in the top 25 that the reranker sorts.");
}

{
  const s = slide("CONTENT", "Result 8: final tests on new real speech");
  const hdr = (t) => ({ text: t, options: { bold: true, color: "FFFFFF", fill: { color: HEX.navy }, align: "center" } });
  const cell = (t, o = {}) => ({ text: t, options: { align: "center", ...o } });
  const rows = [
    [hdr("Test"), hdr("Result"), hdr("Verdict")],
    [cell("Hybrid search beats keyword search (3 new real-speech sets)", { align: "left" }), cell("+0.085 / +0.046 / +0.010 nDCG@10, all significant"), cell("Confirmed", { bold: true, color: HEX.teal })],
    [cell("Distillation from a 568M teacher into the small reranker", { align: "left" }), cell("+0.006 to +0.008 on all 3 test groups, all significant"), cell("Confirmed", { bold: true, color: HEX.teal })],
    [cell("Training on real speech errors beats synthetic ones", { align: "left" }), cell("Never better; much worse on SLUE (0.385 vs 0.447)"), cell("Not supported", { bold: true, color: HEX.coral })],
  ];
  s.addTable(rows, { x: 0.4, y: 1.25, w: 9.2, colW: [3.7, 3.8, 1.7], fontSize: 13, fontFace: "Calibri", color: "1B2333",
    border: { type: "solid", pt: 0.5, color: "C9D3DC" }, rowH: 0.62, fill: { color: "FFFFFF" } });
  card(s, 0.4, 3.95, 9.2, 1.05, "EEF3F7", "p3-note");
  txt(s, [{ text: "Why real speech didn't help: ", options: { bold: true } }, { text: "the real recordings' transcripts had twice the errors of the synthetic ones (15% vs 7.5% WER), so more training questions no longer said what was asked. And a stronger recogniser (Whisper large-v3-turbo) cut India-South's loss from 25% to 9%." }],
    { x: 0.6, y: 4.0, w: 8.8, h: 0.95, fontSize: 13, color: C.text2, valign: "middle" });
  s.addNotes("All three tests used new data that no model had been evaluated on. We report the failed test too: that is part of honest pre-registration.");
}

// ---------------------------------------------------------------- 11. implications
section("Conclusion");
{
  const s = slide("CONTENT", "What this means for building voice agents");
  const items = [
    ["1", "Fix the channel first", "Telephone audio costs 24–58% of quality; the reranker cannot undo it", HEX.coral],
    ["2", "Rerank a hybrid list, not just BM25", "+0.09 nDCG@10 on real speech — far more than any reranker change", HEX.navy],
    ["3", "Adapt with distillation, not clean text", "Clean fine-tuning makes rerankers fragile; distillation is safe and wins on bigger models", "6B4E9B"],
    ["4", "Choose ASR by measured accuracy", "For Indian speakers, en-IN was worse than en-US", HEX.amber],
    ["5", "Budget the reranker", "Rerank fewer passages on CPU, or move the reranker to a GPU", HEX.teal],
  ];
  items.forEach(([n, h, d, col], i) => {
    const y = 1.15 + i * 0.8;
    dot(s, 0.6, y + 0.06, 0.5, col, n, `imp-dot-${i}`);
    txt(s, h, { x: 1.35, y, w: 8.2, h: 0.35, fontSize: 16, bold: true, color: C.text2 });
    txt(s, d, { x: 1.35, y: y + 0.36, w: 8.2, h: 0.32, fontSize: 12.5, color: C.accent5 });
  });
}

// ---------------------------------------------------------------- 12. limitations / future
{
  const s = slide("CONTENT", "Limitations and next steps");
  card(s, 0.5, 1.25, 4.35, 3.75, "EEF3F7", "lim");
  txt(s, "Limitations", { x: 0.7, y: 1.4, w: 4, h: 0.4, fontSize: 17, bold: true, color: C.text2 });
  txt(s, [
    { text: "Training speech is synthetic; real speech is test-only", options: { bullet: { indent: 14 }, breakLine: true } },
    { text: "Real-speech training set small and noisy (1,985 questions)", options: { bullet: { indent: 14 }, breakLine: true } },
    { text: "Small training set (1,184 queries); two reranker families", options: { bullet: { indent: 14 }, breakLine: true } },
    { text: "Distillation gains small in absolute terms (but significant)", options: { bullet: { indent: 14 }, breakLine: true } },
    { text: "Telephone line is simulated", options: { bullet: { indent: 14 } } },
  ], { x: 0.7, y: 1.9, w: 3.95, h: 2.9, fontSize: 14, paraSpaceAfter: 8 });
  card(s, 5.15, 1.25, 4.35, 3.75, HEX.navy, "next");
  txt(s, "Next steps", { x: 5.35, y: 1.4, w: 4, h: 0.4, fontSize: 17, bold: true, color: C.background1 });
  txt(s, [
    { text: "Rerank several ASR guesses (N-best), not one transcript", options: { bullet: { indent: 14 }, breakLine: true } },
    { text: "Larger, cleaner real-speech training data", options: { bullet: { indent: 14 }, breakLine: true } },
    { text: "Distil into larger students", options: { bullet: { indent: 14 }, breakLine: true } },
    { text: "Switch the voice agent to hybrid → reranker", options: { bullet: { indent: 14 }, breakLine: true } },
    { text: "Record real phone queries from our team", options: { bullet: { indent: 14 } } },
  ], { x: 5.35, y: 1.9, w: 3.95, h: 2.9, fontSize: 14, paraSpaceAfter: 8, color: C.background1 });
}

// ---------------------------------------------------------------- 13. closing
{
  const s = slide("TITLE_DARK");
  s.addText("The reranker cannot hear what the transcript lost", { placeholder: "title" });
  s.addText([
    { text: "Speech costs 7–58% of retrieval quality (17% for real Indian-English speech). Clean fine-tuning makes rerankers fragile; label-free distillation avoids it and significantly improves on the original — but the biggest wins are a better first stage and a better recogniser.", options: { breakLine: true } },
    { text: " ", options: { breakLine: true, fontSize: 8 } },
    { text: "Thank you — questions?", options: { bold: true } },
  ], { placeholder: "body" });
}

(async () => {
  await pres.writeFile({ fileName: out });
  await applyTheme(out, THEME);
  console.log("wrote", out);
})();
