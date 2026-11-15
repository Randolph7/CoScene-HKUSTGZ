"""Local (single-node) search over in-memory matrices. Queries arrive as vectors or keywords,
so a peer never runs a model at query time - the node that received the question does that once.
Text search matches keywords against API-written captions (hybrid mode) or, if a node runs
CLIP, compares CLIP vectors."""
from __future__ import annotations

import numpy as np
import unicodedata


SLIDE_WEIGHT = 1.5   # a keyword found in slide/whiteboard text counts more than one in the caption
# bge cosine -> 0..1 relevance. An unrelated slide still scores ~0.3-0.45 against a query,
# so cosines below TEXT_LO count as no match and TEXT_HI and above as a full match.
TEXT_LO, TEXT_HI = 0.40, 0.62
BOTH_BONUS = 0.2     # meaning and exact words both match


def keyword_scores(texts, keywords) -> np.ndarray:
    """Share of query keywords found per photo (0..1.5). Comparable across nodes, so merged
    results from different devices rank fairly."""
    kws = [unicodedata.normalize("NFKC", k).strip().casefold() for k in keywords if k and k.strip()]
    kws = [(word, "".join(word.split())) for word in kws if word]
    if not kws:
        return np.zeros(len(texts), np.float32)
    out = np.zeros(len(texts), np.float32)
    for i, (cap, slide) in enumerate(texts):
        cap = unicodedata.normalize("NFKC", cap).casefold()
        slide = unicodedata.normalize("NFKC", slide).casefold()
        compact_lines = ["".join(line.split()) for line in slide.splitlines()]
        s = 0.0
        for k, compact in kws:
            if k in slide or (compact != k and any(compact in line for line in compact_lines)):
                s += SLIDE_WEIGHT
            elif k in cap:
                s += 1.0
        out[i] = s / len(kws)
    return out


def local_search(db, *, clip_vec=None, face_vec=None, keywords=None, face_threshold=0.4,
                 date_from=None, date_to=None, limit=60, text_vec=None, text_model=None):
    ids, taken, clip, fids, fpids, fmat, texts, text_vectors = db.matrices()
    if len(ids) == 0:
        return []

    mask = np.ones(len(ids), dtype=bool)
    if date_from is not None:
        mask &= taken >= date_from
    if date_to is not None:
        mask &= taken < date_to

    face_score = None
    if face_vec is not None:
        if len(fids) == 0:
            return []
        sims = fmat @ np.asarray(face_vec, np.float32)
        hit = sims >= face_threshold
        best: dict[int, tuple[float, int]] = {}
        for pid, s, fid in zip(fpids[hit], sims[hit], fids[hit]):
            if s > best.get(int(pid), (-1, 0))[0]:
                best[int(pid)] = (float(s), int(fid))
        face_score = np.array([best.get(int(p), (-1.0, 0))[0] for p in ids], dtype=np.float32)
        face_hit = np.array([best.get(int(p), (0, 0))[1] for p in ids], dtype=np.int64)
        mask &= face_score >= face_threshold

    has_text = any(c.strip() or s.strip() for c, s in texts)
    sem = None
    if text_vec is not None:
        # only vectors from the same text model are comparable; other photos get no semantic score
        sem = np.zeros(len(ids), np.float32)
        same = [i for i, e in enumerate(text_vectors) if e is not None and e[0] == text_model]
        if same:
            cos = np.stack([text_vectors[i][1] for i in same]) @ np.asarray(text_vec, np.float32)
            sem[same] = np.clip((cos - TEXT_LO) / (TEXT_HI - TEXT_LO), 0.0, 1.0)
    if sem is not None or (keywords and (has_text or clip_vec is None)):
        kw = keyword_scores(texts, keywords or [])
        if sem is None:
            score, kind = kw, "keyword"
        else:
            score = np.maximum(kw, sem) + BOTH_BONUS * ((kw > 0) & (sem > 0))
            kind = "text"
        mask &= score > 0
    elif clip_vec is not None and clip.shape[1] == len(clip_vec):
        score = clip @ np.asarray(clip_vec, np.float32)
        kind = "semantic"
    elif face_score is not None:
        score = face_score
        kind = "face"
    else:                                   # date-only query: newest first
        score = taken / max(taken.max(), 1.0)
        kind = "date"

    idx = np.where(mask)[0]
    idx = idx[np.argsort(-score[idx])][:limit]
    out = []
    for i in idx:
        r = {"photo_id": int(ids[i]), "score": float(score[i]), "taken_at": float(taken[i]), "kind": kind}
        if face_score is not None:
            r["face_score"] = float(face_score[i])
            r["face_id"] = int(face_hit[i])
        out.append(r)
    return out
