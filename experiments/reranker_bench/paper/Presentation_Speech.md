# Presentation speech — "Does the Reranker Hear You?"

About 12 minutes at a relaxed pace (~130 words per minute). One section per slide. Suggested split for a
team of four: Speaker 1 — slides 1–4, Speaker 2 — slides 5–6, Speaker 3 — slides 7–10,
Speaker 4 — slides 11–13. Lines in *italics* are stage directions, not to be read aloud.

---

## Slide 1 — Title  (~40 s)

Good morning. Our project is called "Does the Reranker Hear You?"

It started from a voice agent we built — an AI that answers customer calls. When someone calls, the agent
converts their speech to text, searches a knowledge base with that text, and reads out an answer.

Our question is simple: the agent searches with what it *heard*, not with what the caller *said*. How much
does that hurt, and can deep learning help the search cope with it?

This project combines our Deep Learning and NLP courses: it involves training a transformer model, and it is
about understanding and retrieving language.

## Slide 2 — The problem  (~60 s)

*Point to the pipeline from left to right.*

Here is the pipeline. The caller speaks. A speech recognition model — we use OpenAI's Whisper — turns it into
text. That transcript is used to search the knowledge base, a reranker reorders the top results, and the best
passage becomes the answer.

*Point to the red box.*

The problem is here, at the transcript. Everything after it only ever sees the transcript.

*Point to the examples.*

These are real outputs from our telephone experiments. Someone said "prunes" — the system heard "I'm going to go
to the bathroom." "Kohlrabi" became "Cole Robbie." "Obtain stock quotes" became "attain top flow."

Once a key word is lost, no later stage can recover it. That is what we set out to measure.

## Slide 3 — Research questions  (~45 s)

We asked three questions.

One: how much do spoken questions hurt search — for keyword search, meaning-based search, and search with a
reranker — over a clean microphone and over a phone line?

Two: the deep learning question. If we fine-tune the reranker on misheard questions, does it become more robust?

Three: a practical one. A voice agent has about one second to reply. How much time does reranking cost?

## Slide 4 — Related work and the gap  (~60 s)

We reviewed the literature before designing the experiments.

A 2022 paper showed that speech errors badly hurt dense retrievers, and that training them on noisy questions
helps — but they explicitly did not study rerankers.

A 2026 benchmark called SQuTR tested many search models on noisy spoken queries — but it has no reranker, and
trains nothing.

And a 2021 paper trained rerankers to handle typing mistakes — but typos are not speech errors. A typo makes a
non-word; speech recognition makes a *real but wrong* word.

So the gap, to our knowledge: nobody has fine-tuned a reranker on speech transcripts, separated that from
ordinary domain training, or tested spoken queries over a telephone line in specialist domains.

## Slide 5 — Data  (~60 s)

We used three standard benchmark datasets from the BEIR benchmark: SciFact for science, NFCorpus for nutrition
and medicine, and FiQA for personal finance. Together that is over 1,200 test questions.

*Point to the bullets on the right.*

We turned every question into speech using five accents — including Indian English — and transcribed it with
Whisper in two conditions: a clean microphone, and a simulated telephone line. The phone line uses the real
telephone settings: 8 kilohertz audio, the standard phone codec, and background chatter.

*Point to the red box.*

Over the phone, Whisper got 19% of words wrong for finance, 39% for science, and 94% for medical questions —
because those questions are only one or two words long, so a single mistake destroys them.

## Slide 6 — Fine-tuning design  (~75 s)

This is the core deep learning experiment.

We started from a pre-trained cross-encoder reranker — a 6-layer transformer with about 23 million parameters —
and fine-tuned it three ways.

FT-clean trains on the original text. This is our *control*. FT-noisy trains on the speech transcripts. FT-mixed
uses both, fifty-fifty.

The important part: all three use exactly the same questions, the same negative examples, the same optimizer
and the same number of steps. The *only* difference is which version of the question the model sees. So if
noisy beats clean, the difference must come from the noise — not from extra data.

For training we used binary cross-entropy loss, the AdamW optimizer with weight decay, learning-rate warm-up and
decay, gradient clipping and dropout — the optimization and regularization methods from our syllabus.

And to make sure results aren't luck, we trained every model with three random seeds, used two different ways of
picking the final model, kept one accent completely unseen, and tested every difference statistically.
Training ran on Kaggle's GPUs, about five minutes per run.

## Slide 7 — Result 1  (~60 s)

First result: speech hurts every system.

*Point to the chart.*

These bars show how much quality each system loses on telephone questions. Science loses around 25 to 31%,
finance around 25%, and medical over 50%.

The key observation is that the reranker — the last pair of bars — loses about the same share as everything
else. It cannot fix the problem, because it only ever sees the broken transcript.

## Slide 8 — Result 2  (~75 s)

Second result — the fine-tuning experiment.

*Point to the grey and blue bars.*

Grey is the original reranker. Blue is the one fine-tuned on clean text. Notice that blue is *lower*, and the gap
grows on spoken questions. Fine-tuning on clean text actually made the reranker *more* fragile to speech: the
loss from typed to telephone grew from about 32% to over 35%.

*Point to the red and green bars.*

Red and green are trained on transcripts. They recover most of that damage, and they beat the clean model on all
three datasets over the phone — statistically significant in five out of six comparisons.

But here is the honest part: none of the fine-tuned models beats the original. With around 1,200 training
questions, noise-aware training *repairs* the damage of fine-tuning, but doesn't add robustness on top.

## Slide 9 — Per-dataset table  (~45 s)

This table shows the same result per dataset for telephone questions. The double-dagger marks mean the result is
significantly better than the clean control.

The results are consistent across seeds — the variation is about one hundredth or less.

One exception: on the medical dataset, every fine-tuned model got worse. Our explanation is that this dataset has
many correct answers per question, but not all of them are labelled — so during training, some correct documents
were treated as wrong ones.

## Slide 10 — Result 3, latency  (~50 s)

Third result: time.

Reranking the top 25 results takes about 1.1 seconds on a CPU — that is the whole time budget of a voice reply.
Reranking only the top 10 takes about 0.4 seconds and keeps roughly half or more of the quality gain. On a GPU,
the full 25 take only 80 milliseconds.

We also tested a bigger 12-layer reranker — it helped only on science — and doubling the input length changed
nothing.

## Slide 11 — Implications  (~45 s)

So what should someone building a voice agent take from this?

One: fix the audio channel first. Telephone audio costs a quarter to half of the quality, and no reranker can
undo it.

Two: never fine-tune a reranker on clean text alone — it makes the system more fragile. Always include speech
transcripts in training.

Three: budget the reranker. On a CPU, rerank fewer passages, or move the reranker to a GPU.

## Slide 12 — Limitations and next steps  (~50 s)

Our study has limitations. Our voices are synthetic, and real human speech is usually harder. We tested one
speech recognition model and one family of rerankers, the training set was small, and the phone line was
simulated.

Our next steps address these directly. There is a public dataset called SD-QA with the same questions read by
real people in eleven English dialects — including North and South Indian English. We plan to test on it, train
on 72,000 real human-spoken questions from HeySQuAD, and try a new training method called consistency
distillation, where the model learns to score a misheard question the same way it would score the correct one.

## Slide 13 — Conclusion  (~30 s)

To conclude: the reranker cannot hear what the transcript lost.

Speech costs 7 to 25% of search quality over a microphone, and 24 to 58% over the telephone. Fine-tuning on clean
text makes rerankers more fragile; training on transcripts repairs most of that.

Thank you. We're happy to take questions.

---

## Likely questions — short answers

- **Why synthetic voices?** To control accent and channel exactly, and test 1,271 questions in two conditions.
  Real voices are our next step with SD-QA.
- **Why does fine-tuning hurt at all?** Small in-domain data (about 1,200 questions) plus incomplete relevance
  labels. The model over-fits to exact wording, which speech destroys.
- **Why three seeds?** One training run can be lucky. Three seeds show the result is stable: seed-to-seed
  variation is about 0.01 or less.
- **What is a cross-encoder?** A transformer that reads the question and a passage together and outputs one
  relevance score — more accurate than keyword search, but slower.
- **What is nDCG@10?** A score from 0 to 1 for how well the top 10 results are ordered, giving more credit to
  correct results near the top.
- **Where is the DL?** Fine-tuning a transformer with BCE loss, AdamW, warm-up and decay, gradient clipping,
  dropout and early stopping, plus a controlled multi-seed experiment.
- **Where is the NLP?** Tokenisation and BM25, dense embeddings, transformer rerankers, speech recognition errors
  and their effect on language understanding.
