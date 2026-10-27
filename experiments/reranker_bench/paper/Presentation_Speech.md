# Presentation speech — "Does the Reranker Hear You?"

About 18 minutes at a relaxed pace (~130 words per minute). One section per slide. Suggested split for a
team of three (Arya Shah, Teerth Shah, Urja Singhi): Speaker 1 — slides 1–6, Speaker 2 — slides 7–13,
Speaker 3 — slides 14–19. Lines in *italics* are stage directions, not to be read aloud.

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

## Slide 3 — Research questions  (~55 s)

We asked four questions.

One: how much do spoken questions hurt search — for keyword search, meaning-based search, and search with a
reranker — over a clean microphone and over a phone line?

Two: the deep learning question. Can we train the reranker to become more robust — either on misheard questions,
or with a label-free method called consistency distillation?

Three: a practical one. A voice agent has about one second to reply. How much time does reranking cost?

Four: do our findings hold for real human voices, across English accents — including Indian English?

## Slide 4 — Related work and the gap  (~60 s)

We reviewed the literature before designing the experiments.

A 2022 paper showed that speech errors badly hurt dense retrievers, and that training them on noisy questions
helps — but they explicitly did not study rerankers.

A 2026 benchmark called SQuTR tested many search models on noisy spoken queries — but it has no reranker, and
trains nothing.

And a 2021 paper trained rerankers to handle typing mistakes — but typos are not speech errors. A typo makes a
non-word; speech recognition makes a *real but wrong* word.

So the gap, to our knowledge: nobody has fine-tuned a reranker on speech transcripts, separated that from
ordinary domain training, tried label-free distillation for rerankers, or tested rerankers on telephone and real
accented speech.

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

## Slide 6 — Fine-tuning design  (~85 s)

This is the core deep learning experiment.

We started from a pre-trained cross-encoder reranker — a 6-layer transformer with about 23 million parameters —
and trained it four ways.

FT-clean trains on the original text. This is our *control*. FT-noisy trains on the speech transcripts. FT-mixed
uses both, fifty-fifty.

The fourth, FT-distill, is our Part 2 method, and it uses no relevance labels at all. We keep a frozen copy of the
original model as a "teacher". The teacher scores the *clean* question against eight passages. The student sees
the *misheard* question and is trained to produce the same scores. In simple words: it learns to treat a misheard
question the way the original model treats the real one.

All four use exactly the same questions, the same passages, the same optimizer and the same number of steps. Only
the training signal differs — so any difference comes from that, not from extra data.

For training we used binary cross-entropy — or KL divergence for distillation — the AdamW optimizer with weight
decay, learning-rate warm-up and decay, gradient clipping and dropout: the optimization and regularization methods
from our syllabus.

To make sure results aren't luck, we trained every model with three random seeds, used two different ways of
picking the final model, kept one accent unseen, and tested every difference statistically. Training ran on
Kaggle's GPUs, about five minutes per run, nine for distillation.

## Slide 7 — Result 1  (~60 s)

First result: speech hurts every system.

*Point to the chart.*

These bars show how much quality each system loses on telephone questions. Science loses around 25 to 31%,
finance around 25%, and medical over 50%.

The key observation is that the reranker — the last pair of bars — loses about the same share as everything
else. It cannot fix the problem, because it only ever sees the broken transcript.

## Slide 8 — Result 2  (~80 s)

Second result — the training experiment. All numbers on this slide and the next are **nDCG@10**: a search-quality
score from 0 to 1 for how well the top 10 results are ordered, with more credit for correct passages near the top.
Higher is better.

*Point to the grey and blue bars.*

Grey is the original reranker. Blue is the one fine-tuned on clean text. Blue is *lower*, and the gap grows on
spoken questions. Fine-tuning on clean text made the reranker *more* fragile: the loss from typed to telephone grew
from about 32% to over 35%.

*Point to the red and green bars.*

Red and green are trained on transcripts. They repair part of that damage — they beat the clean model over the
phone in five of six comparisons — but they still stay below the original.

*Point to the purple bars.*

Purple is distillation. It is the highest bar in all three conditions, and it is the only trained model that is
never significantly worse than the original anywhere. To be honest about the size: its gain over the original is
small and not statistically significant. What it does is avoid the damage that ordinary fine-tuning causes.

## Slide 9 — Per-dataset table  (~45 s)

This table shows the same result per dataset for telephone questions. Double daggers mean significantly better than
the clean control.

Look at NFCorpus, the medical dataset. The original reranker scores 0.157 on phone-line questions — low, because
almost every one- or two-word medical question was misheard. Every model trained with labels made this worse,
dropping to about 0.12, roughly a quarter lower.
Our explanation is that this dataset has many correct answers per question, but not all are labelled, so training
treated some correct documents as wrong. Distillation uses no labels — and it does not have this problem: 0.156.
That supports our explanation.

## Slide 10 — Result 3, latency  (~50 s)

Third result: time.

Reranking the top 25 results takes about 1.1 seconds on a CPU — that is the whole time budget of a voice reply.
Reranking only the top 10 takes about 0.4 seconds and keeps roughly half or more of the quality gain. On a GPU,
the full 25 take only 80 milliseconds.

We also tested a bigger 12-layer reranker — it helped only on science — and doubling the input length changed
nothing.

## Slide 11 — Part 2 data  (~50 s)

Part 1 used synthetic voices. For Part 2 we wanted real people.

We used SD-QA, a public dataset where 747 Wikipedia questions were read aloud by real speakers of eleven English
dialects — including North and South Indian English. Each recording was transcribed by Google's speech recogniser
twice: once with a local model, like the Indian-English model, and once with the US model. That gives 21 test
conditions.

We converted it into a search task over 46,000 Wikipedia passages. And importantly, our rerankers were never trained
on this data — so this tests whether they transfer to real voices.

## Slide 12 — Result 4  (~60 s)

Fourth result: real speech costs about 11% of search quality on average. Indian-English speakers lose the most — 17%
— and South Indian speakers with the Indian recogniser are the worst condition in the whole benchmark, at 22%.

*Point to the red box.*

And a surprise: for most accents, the local recogniser helps — for British, Australian or Nigerian speakers it is
significantly better than the US one. But for Indian speakers it is the opposite: the Indian-English model made more
word errors and gave significantly worse search results than the US model. So a voice agent for Indian callers should
pick its speech model by testing it, not by its name.

## Slide 13 — Result 5  (~60 s)

Fifth result — and probably the most practical one.

*Point to the grey and blue bars.*

Grey is our production pipeline: keyword search, then the reranker. Blue reranks a *hybrid* list instead — keyword
search plus meaning-based search combined. On real speech that jumps from 0.516 to 0.607. For Indian speakers, from
0.47 to 0.55.

The reason: keyword search misses about a fifth of the correct passages entirely on spoken questions, and a reranker
can only reorder what it is given. Changing the reranker moves the score by less than half a point; changing the
first stage moves it by nine.

Distillation, in purple, is the best reranker in every group, but again, the gain is small and not significant after
correcting for multiple tests.

## Slide 14 — Result 6, a modern reranker  (~60 s)

Before running our follow-up experiments, we wrote down our hypotheses and tests and committed them to
GitHub — so we could not change them after seeing results.

We repeated the training study on a modern reranker ten times bigger, bge-reranker-base.

*Point to the blue bars.* Clean fine-tuning again made it more fragile on phone calls — by 2.8 points, and
that difference is statistically significant.

*Point to the purple bars.* And here distillation clearly wins: it beats the original model in 7 of 9
settings and is never worse. On the bigger model, our method works.

## Slide 15 — Result 7, which words break  (~50 s)

We also asked *why* search fails. We matched every question word by word with its transcript.

Misheard content words — names, nouns, numbers — cause the damage. Misheard small words like "the" or "of"
cause almost none. A single misheard name costs about a quarter of the search quality.

And in about half of the failures, the right passage never even reaches the reranker. That is why a better
first search helps more than a better reranker.

## Slide 16 — Result 8, three more pre-registered tests  (~60 s)

These three tests used brand-new real-speech data that no model had seen.

First, hybrid search beat keyword search on all three new sets, and every result is statistically significant.
Our earlier finding is now confirmed.

Second, we distilled from a much bigger teacher model, 568 million parameters, into our small reranker. Now even the
small model significantly beats its original version on all three test groups. The gains are small, under one
point, but they are real.

Third, one prediction failed, and we report it honestly. We expected training on real human speech errors to beat
training on computer-voice errors. It didn't: it was never better, and on one dataset it was much worse. The reason
is that the real transcripts had twice as many errors, so many training questions no longer said what was asked.

And one more finding: a better speech recogniser cut the loss for South Indian speakers from 25% to 9%.

## Slide 17 — Implications  (~50 s)

So what should someone building a voice agent take from this? Five things.

One: fix the audio channel first — telephone audio costs a quarter to half of the quality.

Two: rerank a hybrid list, not just keyword search results.

Three: if you adapt the reranker, use distillation — never fine-tune on clean text alone.

Four: choose the speech recogniser by measuring it on your own callers.

Five: budget the reranker — fewer passages on a CPU, or use a GPU.

## Slide 18 — Limitations and next steps  (~45 s)

Our study has limitations. Training speech is synthetic; real speech is only used for testing. Part 1 and Part 2 use
different speech recognisers. The training set is small, distillation's gain on the small model was not significant
(on the larger model it was), and the hybrid result was an exploratory analysis.

All six pre-registered tests are now finished; five were supported and one was not. Next, we want to rerank several
speech-recognition guesses instead of one transcript, train on larger and cleaner real speech, and switch our own
voice agent to hybrid search with a distilled reranker.

## Slide 19 — Conclusion  (~30 s)

To conclude: the reranker cannot hear what the transcript lost.

Speech costs between 7 and 58% of search quality, and 17% for real Indian-English speakers. Fine-tuning on clean text
makes rerankers fragile; label-free distillation avoids that, and on a larger model it clearly wins. But the biggest win comes from a better first stage.

Thank you. We're happy to take questions.

---

## Likely questions — short answers

- **Why synthetic voices?** To control accent and channel exactly, and test 1,271 questions in two conditions.
  Part 2 then tests real voices with SD-QA.
- **What is consistency distillation?** A frozen copy of the original model scores the clean question; the new
  model learns to give the misheard question the same scores. No relevance labels are needed.
- **Why is distillation's gain so small?** It is anchored to the original model, so it cannot drift far — that
  makes it safe and stable (seed variation ≤ 0.002), but it can't recover words the recogniser removed.
- **Is the hybrid result reliable?** Hybrid → reranker beats dense alone with p < 0.001 on 747 questions × 21
  conditions, but we added this comparison after seeing the data, so we call it exploratory.
- **How did you run it?** Kaggle T4 GPUs: Part 1 training took about 5 minutes per run; Part 2 (distillation
  training plus all SD-QA evaluation) took about 4.6 GPU-hours as two parallel jobs. Retraining on a fresh machine reproduced every validation score exactly.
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
