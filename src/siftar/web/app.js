/* Siftar's web page. Plain JavaScript, no build step, nothing loaded from
 * other sites. Every value from the API is put on the page as text
 * (textContent), never as HTML. Errors are shown in fixed words: server
 * text is never echoed. The page shows counts, states and ids only, except
 * the marking screen of the accuracy check (accuracy.js), which shows one
 * picture at a time, and the Photos page (photos.js). */
"use strict";

(() => {
  const THEME = "siftar.theme";    // localStorage: "light", "dark" or unset
  const INST = "siftar.instance";  // localStorage: the chosen instance id
  const POLL_MS = 5000;
  const POLL_BUSY_MS = 2000; // while a job runs or waits in the queue
  const SLOW_MS = 180; // how long the next page may take before grey blocks show
  const TOAST_MS = 8000; // how long a short message stays
  const ERROR_HOLD_MS = 15000; // how long the refresh leaves an error on the page
  const ACT_MAX_MS = 60000; // an action that never answers doesn't stop the refresh

  // ---------------------------------------------------------------- helpers

  const SVG = "http://www.w3.org/2000/svg";
  const ICONS = {
    sieve: "M3 8h18l-3 9a3 3 0 0 1-3 2H9a3 3 0 0 1-3-2z M8 12h.01 M12 12h.01 M16 12h.01 M10 15h.01 M14 15h.01 M7 4l2 2 M12 3v3 M17 4l-2 2",
    image: "M4 4h16v16H4z M8.5 10a1.5 1.5 0 1 0 0-3 1.5 1.5 0 0 0 0 3z M20 15l-5-5L5 20",
    home: "M3 11l9-7 9 7 M5 10v10h14V10 M10 20v-6h4v6",
    list: "M8 6h13 M8 12h13 M8 18h13 M3 6h.01 M3 12h.01 M3 18h.01",
    flask: "M9 3h6 M10 3v6l-5 9a2 2 0 0 0 2 3h10a2 2 0 0 0 2-3l-5-9V3 M7 15h10",
    undo: "M3 7v5h5 M3.5 12A9 9 0 1 0 6 5.3L3 8",
    sliders: "M4 6h10 M18 6h2 M4 12h4 M12 12h8 M4 18h12 M20 18h0 M16 4v4 M10 10v4 M18 16v4",
    swap: "M7 4L3 8l4 4 M3 8h14 M17 12l4 4-4 4 M21 16H7",
    chip: "M9 3v2 M15 3v2 M9 19v2 M15 19v2 M3 9h2 M3 15h2 M19 9h2 M19 15h2 M6 5h12v14H6z M9 9h6v6H9z",
    gear: "M12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6z M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z",
    search: "M11 18a7 7 0 1 0 0-14 7 7 0 0 0 0 14z M21 21l-4.3-4.3",
    sun: "M12 17a5 5 0 1 0 0-10 5 5 0 0 0 0 10z M12 1v2 M12 21v2 M4.2 4.2l1.4 1.4 M18.4 18.4l1.4 1.4 M1 12h2 M21 12h2 M4.2 19.8l1.4-1.4 M18.4 5.6l1.4-1.4",
    moon: "M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z",
    menu: "M3 6h18 M3 12h18 M3 18h18",
    pause: "M8 5v14 M16 5v14",
    play: "M7 4l13 8-13 8z",
    stop: "M6 6h12v12H6z",
    out: "M14 3h7v7 M10 14L21 3 M19 14v5a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2h5",
    check: "M20 6L9 17l-5-5",
    alert: "M12 9v4 M12 17h.01 M10.3 3.9L1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z",
    shield: "M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z",
    plus: "M12 5v14 M5 12h14",
    refresh: "M21 12a9 9 0 1 1-2.6-6.4L21 8 M21 3v5h-5",
    key: "M15 7a4 4 0 1 1-3.9 4.9L3 20v-3l2-2v-2h2l1.9-1.9A4 4 0 0 1 15 7z M16 10h.01",
    logout: "M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4 M16 17l5-5-5-5 M21 12H9",
    phone: "M7 2h10a1 1 0 0 1 1 1v18a1 1 0 0 1-1 1H7a1 1 0 0 1-1-1V3a1 1 0 0 1 1-1z M11 18h2",
    drag: "M9 5h.01 M15 5h.01 M9 12h.01 M15 12h.01 M9 19h.01 M15 19h.01",
    up: "M6 15l6-6 6 6",
    next: "M9 6l6 6-6 6",
    down: "M6 9l6 6 6-6",
    x: "M18 6L6 18 M6 6l12 12",
    trash: "M3 6h18 M8 6V4h8v2 M6 6l1 14h10l1-14",
    save: "M5 3h11l3 3v15H5z M8 3v5h8 M8 21v-7h8v7",
    spark: "M12 3l1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8z M19 16l.7 2.3L22 19l-2.3.7L19 22l-.7-2.3L16 19l2.3-.7z",
    target: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18z M12 16a4 4 0 1 0 0-8 4 4 0 0 0 0 8z",
    map: "M12 14a2 2 0 1 0 0-4 2 2 0 0 0 0 4z M5 7a2 2 0 1 0 0-4 2 2 0 0 0 0 4z M19 7a2 2 0 1 0 0-4 2 2 0 0 0 0 4z M5 21a2 2 0 1 0 0-4 2 2 0 0 0 0 4z M19 21a2 2 0 1 0 0-4 2 2 0 0 0 0 4z M6.5 6.5l4 4 M17.5 6.5l-4 4 M6.5 17.5l4-4 M17.5 17.5l-4-4",
    pencil: "M12 20h9 M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z",
  };

  function icon(name) {
    const s = document.createElementNS(SVG, "svg");
    s.setAttribute("class", "i");
    s.setAttribute("viewBox", "0 0 24 24");
    s.setAttribute("aria-hidden", "true");
    for (const d of ICONS[name].split(" M")) {
      const p = document.createElementNS(SVG, "path");
      p.setAttribute("d", d.startsWith("M") ? d : "M" + d);
      s.appendChild(p);
    }
    return s;
  }

  // h("tag.class1.class2", {attrs}, ...children). Strings become text nodes.
  function h(sel, attrs, ...kids) {
    const [tag, ...cls] = sel.split(".");
    const el = document.createElement(tag || "div");
    if (cls.length) el.className = cls.join(" ");
    if (attrs && (typeof attrs !== "object" || attrs instanceof Node || Array.isArray(attrs))) {
      kids.unshift(attrs);
      attrs = null;
    }
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === undefined || v === null || v === false) continue;
      if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
      else if (k === "text") el.textContent = v;
      else el.setAttribute(k, v === true ? "" : String(v));
    }
    add(el, kids);
    return el;
  }

  function add(el, kids) {
    for (const k of kids.flat(Infinity)) {
      if (k === null || k === undefined || k === false) continue;
      el.appendChild(k instanceof Node ? k : document.createTextNode(String(k)));
    }
    return el;
  }

  const { move, riseIn, fadeOut, slideRows, update, turns } = window.SiftarMotion;
  const fmt = new Intl.NumberFormat();
  const num = (n) => fmt.format(Number(n) || 0);
  const nb = (n) => h("b.n", { "data-n": Number(n) || 0 }, num(n));

  function when(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return "";
    const s = Math.round((Date.now() - d.getTime()) / 1000);
    if (s < 60) return "just now";
    if (s < 3600) return `${Math.round(s / 60)} min ago`;
    if (s < 86400) return `${Math.round(s / 3600)} h ago`;
    return d.toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" });
  }

  function words(code) {
    return String(code).replace(/[._]/g, " ").replace(/^./, (c) => c.toUpperCase());
  }

  // ------------------------------------------------------------ plain words

  const KINDS = {
    inventory: "Find photos",
    tag: "Tag photos",
    reorganize: "Apply rules",
    transfer: "Copy to another server",
    undo: "Undo",
    score: "Look at photos",
    route: "Sort by style",
    model_switch: "Switch model version",
    model_delete: "Delete a model",
    ocr: "Read text in pictures",
    caption: "Describe pictures",
    speech: "Write down speech in videos",
    learn: "Learn your own tag",
    ai_change: "Change an AI app asked for",
    judge: "Second opinion on tags",
    fix: "Correct tags",
    check: "Get pictures for the accuracy check",
    tag_map: "Count items for the tag map",
    piles: "Find untagged photos that look alike",
    dup_videos: "Find duplicate videos",
  };
  const kindName = (k) => KINDS[k] || words(k);

  const REASONS = {
    kill_switch: "Siftar is paused",
    run_cap: "Reached the limit for one run",
    same_tag: "Runaway-tag check stopped it",
    shift: "Too many existing tags would change",
    breaker: "Immich stopped answering",
    unreadable_items: "Many items in a row couldn't be read",
    waiting_for_key: "Waiting for an Immich key",
    identity_changed: "The Immich server looks different",
    operator: "Stopped by you",
    siftar_fault: "Siftar hit a problem",
    confirm_large: "Touches a large part of the library",
    rules_changed: "Rules, tags or the Leave alone list changed since the dry run",
    leave_alone: "Siftar can't read your Leave alone list (see Settings > Leave alone)",
    target_space: "The target server is nearly full",
    parked_items: "Items set aside after retries",
    destructive_cap: "Reached the limit for removals in one run",
    trash_off: "Trash rules are turned off in Siftar's settings",
    night_window: "Waits for the night: describing pictures goes on in the night window",
    captioner_not_ready: "The captioner isn't running (start the captioner service)",
    judge_turn: "Letting other jobs go first. It goes on by itself",
    judge_holds: "The second opinion stopped far more pictures than expected",
    caption_answers: "The describing model's answers can't be used",
    judge_answers: "The model's answers can't be used",
    whisper_missing: "This Siftar image has no speech tools (whisper-cli and ffmpeg)",
    autotag_models_changed: "Tag new uploads waits: the models or tag mapping changed",
    autotag_batch_paused: "Tag new uploads waits: a batch was stopped by a safety check",
    autotag_batch_failed: "Tag new uploads waits: a batch hit a problem",
    autotag_identity_changed: "Tag new uploads waits: the Immich server looks different",
    rule_facts: "Immich can't tell what a rule asks for",
    rule_drop: "A rule lost more than half of the items it matched last time",
    rule_jump: "One rule matches far more new items than it does in your library",
    autorules_rules_changed: "Sorting new uploads waits: the rules or tags changed",
    autorules_batch_paused: "Sorting new uploads waits: a batch was stopped by a safety check",
    autorules_batch_failed: "Sorting new uploads waits: a batch hit a problem",
    ai_requests: "An AI app asks for your OK",
  };
  const reasonName = (r) => REASONS[r] || words(r);
  const ruleList = (l) => `${l.length === 1 ? "rule" : "rules"} ${l.length > 1 ? `${l.slice(0, -1).join(", ")} and ` : ""}${l[l.length - 1]}`;
  // A job's reason, with the numbers of the rules it is about.
  const reasonOf = (j) => `${j.immich?.accepted ? "Ready to continue" : reasonName(j.reason)}${j.rules && j.rules.length ? ` (${ruleList(j.rules)})` : ""}`;

  const COUNTS = {
    assets_read: "Items read",
    assets_not_told: "Left as they were: Immich didn't tell enough about them yet",
    assets_sorted_before: "Passed over: your rules handled them before",
    assets_left_for_trash_rule: "Left for your own run: a trash rule matches",
    assets_with_text: "Items with text",
    videos_listened: "Videos listened to",
    videos_silent: "Videos too quiet for speech",
    videos_no_sound: "Videos with no sound we could read",
    lines_read: "Lines of text read",
    blocks_added: "Text blocks added",
    blocks_replaced: "Text blocks updated",
    blocks_removed: "Text blocks taken out",
    blocks_changed_by_you: "Text you changed, left alone",
    blocks_removed_by_you: "Text you removed, left alone",
    blocks_not_restorable: "Removed text that can't come back",
    assets_left_to_you: "Pictures left to you",
    assets_changed_while_reading: "Descriptions changed while reading, skipped",
    tags_kept_off_for_safety: "Tags kept off by the child-safety filter",
    own_kept_off_for_safety: "An AI app's use of your tags and albums, kept off by the child-safety filter",
    own_tags_gone: "Your own tags that no longer exist, not put back",
    own_albums_gone: "Places in your own albums that no longer exist, not put back",
    albums_kept_out_for_safety: "Kept out of albums by the child-safety filter",
    length_short: "Short texts",
    length_medium: "Medium texts",
    length_long: "Long texts",
    assets_changed: "Items to change",
    assets_unchanged: "Items unchanged",
    assets_ok: "Items done",
    assets_failed: "Failed, will retry",
    assets_parked: "Set aside",
    assets_safety_skipped: "Dropped by child-safety filter",
    assets_left_alone: "Left alone: on your list, or someone under 18",
    stacks_left_alone: "Bursts with an item that is left alone, not stacked",
    dup_left_alone: "Duplicate groups with an item that is left alone",
    merge_left_alone: "Items left alone, not moved in merges",
    adopt_left_alone: "Albums on your Leave alone list, not adopted",
    assets_scored: "Items scored",
    assets_sorted: "Items sorted by style",
    examples_used: "Examples learned from",
    others_used: "Other items compared",
    answers_used: "Of your yes and no answers, learned from",
    near_copies_passed_over: "Near copies of a picture, not asked about twice",
    seeded_by_words: "Versions started from your words",
    examples_not_checked_yet: "Examples the library check hasn't seen yet",
    embeddings_fetched: "Items read by Immich's picture model",
    embeddings_reused: "Items already read before",
    items_scored: "Items scored",
    items_unreadable: "Items the picture model couldn't read",
    photos_without_tags: "Photos without tags, compared",
    photos_with_tags: "Photos that have enough tags already",
    photos_waiting_for_a_look: "Photos a model still has to look at",
    pictures_kept_back_for_safety: "Kept back by the child-safety filter",
    piles_found: "Piles found",
    videos_listed: "Videos that can be compared",
    videos_to_read: "Videos to read",
    videos_read: "Videos read",
    videos_compared: "Videos compared",
    videos_of_no_fitting_length: "Videos with no other of about the same length",
    videos_without_length: "Videos Immich gave no length for",
    videos_too_short: "Videos under 3 seconds, left out",
    videos_too_big: "Videos over the size or length limit, left out",
    videos_unreadable: "Videos that couldn't be read",
    videos_changed_since: "Videos that changed since the list was read",
    videos_passed_over: "Moving parts of live photos, and locked or trashed videos, left out",
    videos_not_known_yet: "Videos the library check hasn't seen yet",
    videos_waiting_for_a_look: "Videos a child-safety model still has to look at",
    videos_kept_back_for_safety: "Kept back by the child-safety filter",
    videos_that_repeat: "Videos whose movement repeats itself, left out",
    dup_video_groups: "Groups of duplicate videos found",
    dup_pairs_immich_has: "Pairs Immich's own list has too",
    dup_pairs_stacked: "Pairs in one stack already",
    immich_list_not_allowed: "Immich's own duplicate list couldn't be read (duplicate.read)",
    items_with_score: "Items with a score",
    learned_held_for_safety: "Your own tags held back until the child-safety models have run",
    detector_held_for_safety: "Detector tags held back until the child-safety models have run",
    tags_short_of_agreement: "Tags left out (not enough models agreed)",
    tags_moved_by_merge: "Tags replaced by the tag they were merged into",
    trash_rules_waiting_for_ok: "Trash rules on merged tags, waiting for you to check them again",
    trash_rules_waiting_for_tag_run: "Trash rules left out, waiting for a tag run (some items still have a tag from a merge you took apart)",
    agreement_settings_unreachable: "Agreement settings no mapping can meet (more models asked for than map to the tag)",
    judge_held_for_safety: "Second opinions held back until the child-safety models have run",
    judge_needs_safety_model: "Second opinions need a model with the child-safety labels switched on",
    judge_changes_nothing: "No tag asks for two models to agree, so a second opinion can't change any",
    questions_asked: "Tags asked about",
    pictures_judged: "Pictures it answered about",
    pictures_held: "Pictures stopped by its child-safety answer",
    pictures_not_cleared: "Pictures no child-safety model has checked, not shown to it",
    videos_skipped: "Videos skipped",
    tags_sure: "Tags it is sure of",
    tags_maybe: "Tags it isn't sure of (not counted)",
    tags_both_say: "Tags it agrees with",
    tags_not_confirmed: "Tags it didn't confirm",
    tags_reaching_agreement: "Tags that reach enough models with its vote",
    tags_left_out_by_you: "Tags left out because you said so",
    tags_only_second_opinion: "Tags only a second opinion backed, left out",
    detectors_need_safety_model: "Detector tags need a model with the child-safety labels switched on",
    pictures_ready: "Pictures ready to look at",
    pictures_unreadable: "Pictures that couldn't be opened, left out",
    pictures_kept_back_for_safety: "Pictures kept back by the child-safety check",
    learned_unavailable: "Your own tags skipped (picture model not answering)",
    assets_unreadable: "Items the style check couldn't read",
    assets_two_styles: "Items with two styles",
    assets_skipped_other_style: "Items left out (other style)",
    style_photo: "Photos",
    style_drawing: "Drawings",
    style_3d: "3D renders",
    style_text: "Text and screenshots",
    style_unknown: "Style not clear",
    tags_added: "Tags added",
    tags_removed: "Tags removed",
    tags_created: "Tags created",
    tags_kept: "Tags kept",
    tags_already_present: "Tags already there",
    tags_left_off_by_ai: "Tags kept off, as an AI app was allowed to",
    tags_left_off_by_you: "Tags kept off, as you took them off",
    tags_left_to_you: "Tags left as you corrected them",
    left_out_not_checked: "Left out: not checked for child safety yet",
    left_out_changed_since: "Left out: changed since the practice run",
    album_items_yours: "Left in the album: you put them there",
    album_gone: "Album not found",
    album_name_taken: "Album name already used",
    tags_blocked_safety: "Tags blocked by safety filter",
    tags_dropped_by_limit: "Tags over the per-group limit",
    tags_gone_already: "Tags already gone",
    fields_set: "Details set",
    fields_restored: "Details put back",
    fields_user_changed: "Left alone: you changed them",
    albums_created: "Albums created",
    album_adds: "Added to albums",
    album_removes: "Taken out of albums",
    rule_conflicts: "Rule overlaps (higher rule wins)",
    picked: "Items picked",
    already_there: "Already on the target",
    to_copy: "Items to copy",
    megabytes_to_copy: "Size to copy (MB)",
    copied: "Items copied",
    megabytes_copied: "Copied (MB)",
    target_free_megabytes: "Free on the target (MB)",
    locked_skipped: "Locked items left out",
    hidden_skipped: "Hidden items left out",
    too_large_skipped: "Too large, left out",
    motion_parts_not_carried: "Live photo motion not copied",
    in_target_trash: "In the target's trash, left alone",
    details_carried: "Details carried over",
    done_before: "Done in an earlier run",
    tags_not_on_source: "Tags missing on the source",
    other_types_skipped: "Other kinds left out",
    copies_trashed: "Copies moved to the trash",
    to_move: "Originals to move to the trash",
    moved: "Originals moved to the trash",
    kept_on_source_motion: "Live photo parts kept on the source",
    kept_on_source_unchecked: "Kept on the source: copy didn't check out",
    originals_restored: "Taken out of the trash",
    to_trash: "Items to move to the trash",
    trashed: "Moved to the trash",
    trash_skipped_favorite: "Favourites kept out of the trash",
    already_in_trash: "Already in the trash",
    stacks_to_make: "Stacks to make",
    items_to_stack: "Items to stack",
    stacks_made: "Stacks made",
    items_stacked: "Items stacked",
    stack_already_stacked: "Already in a stack, left alone",
    stacks_skipped: "Bursts too small after checks",
    stack_no_date: "No date taken, not stacked",
    stacks_taken_apart: "Stacks taken apart",
    stacks_changed_by_you: "Stacks you changed, left alone",
    albums_to_rename: "Albums to rename",
    albums_renamed: "Albums renamed",
    rename_missing: "Albums to rename not found",
    rename_taken: "New album name already used",
    rename_not_siftars: "Not Siftar's album, name kept",
    items_to_merge: "Items to move in merges",
    items_merged: "Items moved in merges",
    merge_user_items: "Of those, items you put there",
    albums_left_empty: "Siftar albums left empty (kept)",
    merge_source_missing: "Albums to merge not found",
    merge_not_siftars: "Not Siftar's album, not merged",
    merge_not_inventoried: "Items not yet known to Siftar",
    albums_to_adopt: "Your albums to hand to Siftar",
    albums_adopted: "Your albums handed to Siftar",
    albums_let_go: "Albums handed back to you",
    adopt_missing: "Album to adopt not found",
    adopt_not_yours: "Album belongs to someone else, left alone",
    adopt_name_taken: "Name for an adopted album already used",
    adopt_already_siftar: "Already a Siftar album",
    adopt_in_use: "Still used by a later job, kept",
    dup_groups: "Duplicate groups from Immich",
    dup_yours: "Groups of videos you said are the same",
    dup_yours_left_out: "Groups you said are the same, left out: joined with another one they would hold two you said are not",
    dup_said_apart: "Immich's groups left out: they hold two videos you said are not the same",
    dup_video_changed: "Groups you said are the same, dropped because a video changed",
    dup_not_inventoried: "Duplicates not yet known to Siftar",
    dup_stacks_to_make: "Duplicate stacks to make",
    dup_stacks_made: "Duplicate stacks made",
    dup_already_stacked: "Duplicate groups already in a stack",
    dup_stacked_before: "Duplicate groups stacked before",
  };
  // The same counts read differently before and after: a dry run hasn't
  // added anything, and a real run has.
  const COUNTS_DRY = {
    tags_added: "Tags to add",
    tags_removed: "Tags to remove",
    tags_created: "New tags to create",
    fields_set: "Details to set",
    fields_restored: "Details to put back",
    albums_created: "Albums to create",
    album_adds: "To add to albums",
    album_removes: "To take out of albums",
    blocks_added: "Text blocks to add",
    blocks_replaced: "Text blocks to update",
    blocks_removed: "Text blocks to take out",
    copies_trashed: "Copies to move to the trash",
    originals_restored: "To take out of the trash",
    stacks_taken_apart: "Stacks to take apart",
    assets_ok: "Items checked",
  };
  const COUNTS_REAL = { assets_changed: "Items changed" };
  // mode: "dry_run" or "live" (left out: the plain names)
  const countName = (k, mode) => (mode === "dry_run" && COUNTS_DRY[k]) || (mode === "live" && COUNTS_REAL[k]) || COUNTS[k] || words(k);

  const ACTIONS = {
    "tag.add": "tags added",
    "tag.remove": "tags removed",
    "tag.create": "tags created",
    "you.tag_add": "tags you added",
    "you.tag_remove": "tags you took off",
    "ai.tag_add": "tags added for an AI app",
    "ai.tag_remove": "tags removed for an AI app",
    "album.add": "added to albums",
    "album.remove": "removed from albums",
    "album.create": "albums created",
    "album.rename": "albums renamed",
    "album.adopt": "albums handed to Siftar",
    "album.merge_in": "moved into albums",
    "album.merge_out": "moved out of albums",
    "ai.album_add": "put in albums for an AI app",
    "ai.album_remove": "taken out of albums for an AI app",
    "ai.own_tag_add": "of your own tags added for an AI app",
    "ai.own_tag_remove": "of your own tags removed for an AI app",
    "ai.own_album_add": "put in your own albums for an AI app",
    "ai.own_album_remove": "taken out of your own albums for an AI app",
    "ai.own_album_rename": "of your own albums renamed for an AI app",
    "asset.update": "details changed",
    "asset.upload": "copies made",
    "asset.trash": "moved to the trash",
    "asset.retire": "moved to the trash",
    "stack.create": "stacks made",
    "stack.delete": "stacks taken apart",
    "asset.restore": "taken out of the trash",
    "model.switch": "model version switched",
    "model.delete": "model deleted",
    "learned.switch": "your own tag switched",
  };

  // Errors in fixed words only. Unknown codes get a generic line.
  const ERRORS = {
    // AI access
    ai_name: "Give the connection a name.",
    ai_link_closed: "This link can't be used any more. Press Link again in Settings > AI access, then connect from Claude.",
    ai_needs_https: "Siftar needs an https address first: [api] public_url in the settings file.",
    ai_not_allowed: "This app may no longer do that. Change its permission first.",
    name_not_available: "One of these names can't be used any more.",
    ai_tag: "Type the tag you want to hide.",
    ai_too_many: "That's as many as Siftar keeps. Remove one first.",
    leave_address: "That isn't the address of an album or person. Open it in Immich and copy the address of the page.",
    leave_tag: "Type the full name of the tag.",
    leave_siftars: "That is one of Siftar's own tags or albums. Only your own can go on this list.",
    leave_there: "That is on the list already.",
    leave_many: "That's as many as the list holds (200). Take one off first.",
    unauthorised: "That key didn't work.",
    not_found: "That isn't there any more.",
    tags_unanswered: "First say whether the tag that goes on nearly everything is right. The page of the dry run asks.",
    tags_left_out: "You left a tag out since. Start a new dry run first.",
    tag_not_asked: "This job doesn't ask about that tag any more. Reload the page.",
    invalid: "Some of the choices aren't valid.",
    model_required: "Pick a model first. It has to be switched on in Models.",
    fix_too_many: "That's more than Siftar changes in one go (1,000 items). Save fewer at once.",
    fix_not_now: "Siftar is still getting this page ready, or reading your Leave alone list. Try again in a minute.",
    fix_tag_unknown: "One of these tags can't be used here. Reload the page and pick another.",
    fix_nothing: "There is nothing to change: Immich has it that way already, or the items can't be corrected now.",
    fix_gone: "That correction isn't there any more. Reload the page.",
    fix_under_way: "That is being undone already.",
    nothing_to_retry: "None of these can be tried again any more.",
    steps_running: "Siftar is already working through these steps.",
    mapping_invalid: "Siftar can't read your tag mapping file. Run siftar tag check-mapping on the server to see where the mistake is.",
    no_models: "No model is switched on yet. Add one in Models and switch it on.",
    models_not_mapped: "Your tag mapping file has no lines for the models you switched on, so they can't add tags. Add their labels to mapping.toml.",
    ml_url_missing: "This server has no machine-learning address set, so Siftar can't sort by style. Add it in Settings > Immich servers.",
    ocr_off: "Reading text in pictures is switched off. Switch it on in Models > Text, speech and more first.",
    ocr_model_missing: "The text reader isn't switched on yet. Add it from the catalogue and switch it on in Models first.",
    captions_off: "Describing pictures is switched off. Switch it on in Models > Text, speech and more first.",
    caption_model_missing: "The picture describer isn't switched on yet. Add it from the catalogue and switch it on in Models first.",
    judge_off: "The second opinion is switched off. Switch it on in Models > Text, speech and more first.",
    judge_unknown: "That model isn't set up for second opinions.",
    judge_model_missing: "That model isn't switched on yet. Add it from the catalogue and switch it on in the models list first.",
    judge_no_tags: "Your tag mapping has no tags to ask about.",
    judge_needs_safety_model: "Switch on a model with the child-safety labels first, and use it in your tag mapping. The second opinion only sees pictures such a model has cleared.",
    speech_off: "Writing down speech is switched off. Switch it on in Models > Text, speech and more first.",
    speech_model_missing: "The speech listener isn't switched on yet. Add it from the catalogue and switch it on in Models first.",
    not_in_catalogue: "That model isn't in Siftar's catalogue.",
    ml_url_policy: "That machine-learning address isn't allowed. Plain http works only on private addresses; anything else needs https.",
    mapping_missing: "There is no tag mapping file yet, so there is nothing to tag with.",
    rules_missing: "There is no rules file yet.",
    rules_invalid: "The rules file has a mistake in it. Run siftar rules check on the server to see where.",
    not_a_finished_dry_run: "Only a finished dry run can be written for real.",
    already_written: "This dry run has already been written for real. Start a new dry run to write again.",
    cannot_undo: "Only a finished real run can be undone.",
    not_paused: "That job isn't waiting to go on. It may have started again already.",
    stopped_no_place: "Siftar didn't keep this job's place when it stopped, so it can't go on from there. Start a new one.",
    stopped_replaced: "A newer job of the same kind took its place, so this one can't go on.",
    stopped_undone: "What this job did was undone, so it can't go on.",
    stopped_changed: "What it goes by changed since it was stopped (its settings, models, scores, tags or the Leave alone list). The rest wouldn't match the first part, so start a new one.",
    stopped_too_old: "Its dry run is too long ago to go by. Start a new dry run.",
    stopped_dismissed: "You dismissed the dry run it was written from, so it can't go on. Open that dry run and press Put back first.",
    not_stoppable: "That job can't be stopped now.",
    clear_busy: "A job is running or in the queue. Wait until it is done, or stop it, then try again.",
    clear_under_way: "Siftar is clearing already.",
    clear_no_worker: "Siftar's worker isn't running, and it does the clearing. Start it, then try again.",
    not_dismissable: "Only a finished dry run can be dismissed.",
    not_deletable: "Only a transfer's dry run that isn't queued or running can be deleted.",
    delete_in_use: "This dry run has a real run, so Siftar keeps both. Undo and History need them.",
    dismissed: "You dismissed this dry run. Put it back first to write it.",
    roles: "Those servers aren't set up for copying. In Siftar's settings, the source needs the source role and the target needs the target role.",
    confirm_target: "The server name you typed doesn't match. Nothing was moved.",
    network: "Couldn't reach Siftar. Check that it is running.",
    not_ready: "That version isn't ready to switch on. It may have been tested again since.",
    same_version: "That version is already in use.",
    paused: "Siftar is paused. Resume it first, then try again.",
    busy: "A running job is using the models. Wait until it has finished, or stop it on the Jobs page, then try again.",
    dry_run_first: "Look at what would change first, then try again.",
    model_deleted: "That version has been deleted, so there is nothing to go back to. You can add the model again under Add models.",
    model_deleting: "Siftar is still deleting that model. Try again in a minute.",
    not_active: "That model isn't switched on.",
    changed_since: "The model was switched since then, so this can't be put back.",
    nothing_to_undo: "There is nothing to switch back.",
    fetcher_unreachable: "Siftar's downloader can't be reached. Check that the fetcher is running and can see the requests folder.",
    rule_invalid: "Some rules need fixing first. They are marked in the list.",
    album_invalid: "Some album clean-ups need fixing first. They are marked under Album clean-ups.",
    rules_changed_on_disk: "The rules file was changed on the server after this page loaded it, so Siftar didn't save over it. Press Discard changes to load the new file.",
    rules_changed_since: "The rules file has changed since that save, so undo would throw away newer edits. Nothing was changed.",
    already_undone: "That save was already undone.",
    backup_missing: "The backup for that save is missing from Siftar's data folder, so it can't be put back.",
    rules_readonly: "Siftar can't write the rules file. Check that its folder isn't read-only.",
    no_change: "Nothing has changed, so there is nothing to save.",
    too_many: "That's more than Siftar allows in one rules file.",
    not_a_rule: "Something in these rules isn't valid.",
    // sign-in
    wrong_sign_in: "That username or password isn't right.",
    wrong_code: "That code isn't right, or it was already used. Codes change every 30 seconds.",
    too_many_attempts: "Too many tries. Wait 15 minutes and try again, or sign in with a passkey.",
    weak_password: "Use a password of at least 12 characters.",
    bad_username: "Choose a username of 1 to 64 characters.",
    passwords_differ: "The two passwords don't match.",
    already_set_up: "Siftar is already set up. Sign in instead.",
    setup_needed: "Siftar isn't set up yet.",
    start_again: "That took too long. Sign in again.",
    password_needed: "Type your password to continue.",
    wrong_password: "That password isn't right.",
    challenge_expired: "That took too long. Try again.",
    no_origin: "Your browser didn't say which page this came from, so Siftar refused it.",
    bad_origin: "This page's address doesn't match Siftar's. If Siftar is behind a proxy, set public_url in its settings file.",
    wrong_origin: "This page's address doesn't match Siftar's. If Siftar is behind a proxy, set public_url in its settings file.",
    wrong_site: "That passkey belongs to a different address.",
    passkey_cancelled: "The passkey wasn't used. Nothing changed.",
    passkey_browser_old: "This browser can't add passkeys to Siftar. Try an up-to-date browser.",
    unknown_passkey: "Siftar doesn't know that passkey.",
    unsupported_key: "That kind of passkey isn't supported.",
    not_verified: "The passkey didn't check it was you (fingerprint, face or PIN).",
    not_present: "The passkey didn't check it was you (fingerprint, face or PIN).",
    counter_went_back: "That passkey looks copied, so Siftar refused it.",
    bad_signature: "That passkey didn't check out.",
    wrong_challenge: "That took too long. Try again.",
    bad_client_data: "That passkey answer didn't check out.",
    bad_authenticator_data: "That passkey answer didn't check out.",
    bad_encoding: "That passkey answer didn't check out.",
    bad_key: "That passkey answer didn't check out.",
    totp_already_on: "An authenticator app is already set up.",
    bad_name: "Give the passkey a name of 1 to 64 characters.",
    passkey_exists: "That passkey is already added.",
    bad_email: "That doesn't look like an email address.",
    reset_link_expired: "That reset link has expired or was already used. Ask for a new one.",
    reset_unavailable: "Password reset by email isn't set up on this server.",
    no_email: "Add an email address first.",
    mail_not_set_up: "Email isn't set up on this server.",
    mail_failed: "Siftar couldn't send the email. Check the mail settings on the server.",
    protection_needed: "Add a passkey or an authenticator app first.",
    too_many_passkeys: "That's the most passkeys Siftar keeps. Remove one first.",
    // your own (learned) tags
    name_invalid: "Use 1 to 64 letters, numbers, spaces or simple punctuation, with no slashes.",
    name_safety: "Siftar never makes tags about children or young people, so it can't use that name.",
    source_invalid: "Type the tag or album name exactly as it appears in Immich.",
    source_safety: "Siftar never learns from tags or albums about children or young people.",
    phrase_invalid: "Use up to 120 letters, numbers, spaces or simple punctuation.",
    phrase_safety: "Siftar never makes tags about children or young people, so it can't use those words.",
    source_is_siftar: "That's one of Siftar's own tags. Pick a tag you made yourself.",
    no_such_version: "That version isn't there.",
    threshold_step: "Pick one of the steps on the slider.",
    clip_changed: "Immich's picture model has changed since this version learned. Learn again first.",
    ml_missing: "This server has no machine-learning address set. Add it in Settings > Immich servers.",
    learned_same_version: "Nothing to change: that version is already in use.",
    learned_name_taken: "You already have one of your own tags with that name on this server.",
    learned_too_many: "That's the most of your own tags Siftar keeps on one server (50). Remove one first.",
    learned_not_checked: "Check the examples first. Siftar needs to find them in Immich.",
    teach_open: "You're still answering for one of your own tags or a pile. Finish that or end it first.",
    learned_busy: "Siftar is still learning or scoring this tag, or it is switched on. Wait for the job, or switch it off first.",
    // piles of photos without tags
    piles_busy: "A search is already under way. Wait for it, or stop it first.",
    piles_old: "These piles are out of date. Search again.",
    pile_too_few: "Too few photos of this pile are left to learn from. Siftar needs at least 20. Nothing was changed.",
    // duplicate videos
    dups_busy: "A search is already under way. Wait for it, or stop it first.",
    dups_old: "This search is out of date: your models, your tag mapping or your Leave alone list changed. Search again.",
    dups_apart: "You said before that two of these are not the same. Press Forget what I said was not the same first, or leave one of them out.",
    // accuracy check
    check_open: "A check is already open. Finish it or end it first.",
    check_not_open: "That check isn't open any more, or this picture was already answered.",
    check_working: "Siftar is still getting the pictures. Wait, or stop the job first.",
    tag_unknown: "Siftar doesn't know that tag yet. Do a quick check first, then pick it from the list.",
    suggestion_changed: "That suggestion has changed since this page loaded. Reload the page to see it as it is now.",
    no_last_answer: "There is no answer left to take back.",
    models_changed: "A model was switched since this check began, so it was ended. Start a new one.",
    pictures_no_folder: "Siftar has no memory folder to hold the pictures in yet. The Accuracy page says what to add.",
    pictures_not_ram: "The folder for the pictures is on a disk, not in memory, so Siftar won't use it.",
    // Immich servers (Settings > Immich servers)
    name_taken: "There's already a server with that name. Pick another name.",
    url_policy: "That address isn't allowed. Use https, or plain http only for an address on your home network (like http://immich-server:2283). Don't put a user name or password in it.",
    url_required: "Enter the server's address.",
    open_url_policy: "That isn't an address a browser can open. It looks like https://photos.example.com, without a user name or password.",
    key_required: "Enter the API key. A new address, or a server moved from the settings file, needs its key typed again.",
    keyring_missing: "Siftar's worker isn't ready to keep keys safe yet. Check that it is running and that its keyring folder belongs to user 1000, then try again.",
    check_not_passed: "The connection test didn't pass, so nothing was saved.",
    check_used: "That test was already used. Test again, then save.",
    check_too_old: "That test is more than 15 minutes old. Test again, then save.",
    check_other_server: "That test was for a different server. Test again, then save.",
    new_account: "That key belongs to a different Immich account. Type the server's name to confirm.",
    roles_required: "Pick at least one thing Siftar may do on this server.",
    in_use: "Jobs still use this server. Let them finish or stop them first.",
    set_in_file: "This server is set in Siftar's settings file. Remove it there.",
    confirm_name: "The name you typed doesn't match. Nothing was removed.",
    server_changed_since: "This server has changed since then, so that change can't be undone. Undo the newer change first.",
    server_version: "An Immich update can't be undone from here.",
    version_moved: "Immich's version changed again, so nothing was accepted. Reload the page to see it.",
    job_waits: "The new version is accepted, but this job didn't go on: it was changed meanwhile, or its other server changed too. Look at it again.",
    version_untested: "This Siftar version isn't tested with that Immich version yet. Look for a Siftar update first.",
    new_account_here: "The key now belongs to a different Immich account, so nothing was accepted. Check the server in Settings.",
    check_waiting: "Siftar's worker hasn't answered yet, so nothing was accepted. Check that it's running, then try again.",
    server_updated_since: "Immich was updated since then, so that change can't be undone. Press Edit and change the server back by hand.",
    server_undone: "That change was already undone.",
    server_undo_of_undo: "An undo can't be undone. Make the change again instead.",
    // settings: notifications
    test_required: "Send a test first. Switching on needs a test that arrived, from the last 15 minutes, to the same place.",
    too_soon: "Wait half a minute between tests.",
    not_set_up: "This one isn't set up in Siftar's settings file yet.",
    no_change: "It's already like that.",
    // tag map
    mapping_changed: "The tags were changed in another window since this page loaded. Reload the page and try again.",
    change_invalid: "Siftar can't make that change any more. Reload the page to see how the tags are now.",
    already_undone: "That change was already undone.",
    changed_since: "It has changed since then, so that change can't be undone. Undo the newer change first.",
    // settings: security
    same_password: "The new password is the same as the old one.",
    totp_off: "Two-factor is already off.",
    last_factor: "Add a passkey or an authenticator app first, so your account always has a second check.",
  };

  // Why a connection test failed, in plain words.
  const CHECK_FAILS = {
    http_auth: "Immich didn't accept that API key.",
    connect: "Siftar couldn't reach that address. Check it, and that Siftar's worker is on the same network as Immich.",
    timeout: "That address didn't answer in time.",
    bad_response: "Something answered at that address, but it doesn't look like Immich.",
    http_404: "Something answered at that address, but it doesn't look like Immich.",
    http_4xx: "Immich refused the request. Check the API key's permissions.",
    http_5xx: "Immich answered with an error. Try again in a minute.",
    http_429: "Immich is busy. Try again in a minute.",
    secret_missing: "Siftar couldn't open the saved key. Type the key again.",
    url_policy: "That address isn't allowed. Use https, or plain http only on your home network.",
    not_found: "That server isn't set up any more.",
  };

  // What Siftar may do on a server, in plain words.
  const ROLES = [
    ["tag", "Tag photos", "Add Siftar's tags to items"],
    ["reorganize", "Sort with rules", "Albums, archive, favourites and the other rule actions"],
    ["source", "Copy from here", "A transfer's source"],
    ["target", "Copy to here", "A transfer's target"],
  ];
  const roleName = (r) => (ROLES.find((x) => x[0] === r) || [r, words(r)])[1];

  class ApiError extends Error {
    constructor(code, status) {
      super(code);
      this.code = code;
      this.status = status;
    }
    get plain() {
      return ERRORS[this.code] || `Something went wrong (code ${this.status || "?"}).`;
    }
  }

  // ------------------------------------------------------------------- API

  async function api(path, body) {
    // The session is an HttpOnly cookie; the page never sees it.
    const opts = { headers: {}, credentials: "same-origin" };
    if (body !== undefined) {
      opts.method = "POST";
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    let r;
    try {
      r = await fetch(`api/${path}`, opts);
    } catch {
      throw new ApiError("network", 0);
    }
    let data = null;
    try {
      data = await r.json();
    } catch {
      data = null;
    }
    if (r.status === 401 && data && data.error === "unauthorised") {
      showLogin(true);
      throw new ApiError("unauthorised", 401);
    }
    if (r.status === 401 && data && data.error === "protection_needed") {
      showChoice();
      throw new ApiError("unauthorised", 401);
    }
    if (!r.ok) {
      const code = data && typeof data.error === "string" && ERRORS[data.error] ? data.error : "";
      const err = new ApiError(code, r.status);
      // Problem codes and rule numbers only; the page turns them into fixed words.
      if (data && Array.isArray(data.problems)) err.problems = data.problems;
      throw err;
    }
    return data;
  }

  // ----------------------------------------------------------------- theme

  function applyTheme() {
    const t = localStorage.getItem(THEME);
    const dark = t ? t === "dark" : matchMedia("(prefers-color-scheme: dark)").matches;
    document.documentElement.classList.toggle("dark", dark);
    const b = document.getElementById("theme-btn");
    if (b) {
      b.replaceChildren(icon(dark ? "sun" : "moon"));
      b.setAttribute("aria-label", dark ? "Use light theme" : "Use dark theme");
    }
  }
  matchMedia("(prefers-color-scheme: dark)").addEventListener("change", applyTheme);

  // ------------------------------------------------------------- components

  function btn(label, opts = {}) {
    const cls = opts.kind ? `button.btn.${opts.kind}` : "button.btn";
    return h(cls, { type: "button", onclick: opts.onclick, disabled: opts.disabled, title: opts.title },
      opts.icon ? icon(opts.icon) : null, label);
  }

  function linkBtn(label, href, kind) {
    return h(kind ? `a.btn.${kind}` : "a.btn", { href }, label);
  }

  function pill(text, kind) {
    return h(kind ? `span.pill.${kind}` : "span.pill", text);
  }

  // A dry run works out what would change and writes nothing; a real run
  // writes it. The same two words everywhere on the page.
  function modePill(mode) {
    return mode === "live" ? pill("Real run", "p") : pill("Dry run");
  }

  function statePill(state, reason) {
    switch (state) {
      case "pending": return pill("Queued");
      case "running": return pill("Running", "p");
      case "paused": return reason === "operator" ? pill("Stopped") : pill("Paused for you", "warn");
      case "done": return pill("Done", "ok");
      case "failed": return reason === "operator" ? pill("Stopped") : pill("Failed", "err");
      default: return pill(words(state));
    }
  }

  function card(title, ...kids) {
    return h("section.card", title ? h("h2", title) : null, ...kids);
  }

  // Whole seconds since an ISO time (null if there isn't one).
  function secsSince(iso) {
    const t = iso ? new Date(iso).getTime() : NaN;
    return Number.isNaN(t) ? null : Math.max(0, Math.round((Date.now() - t) / 1000));
  }

  // A length of time in words: "40 s", "3 min", "1 h 5 min".
  function span(s) {
    if (s < 60) return `${Math.max(1, Math.round(s))} s`;
    const m = Math.round(s / 60);
    if (m < 60) return `${m} min`;
    const hrs = Math.floor(m / 60);
    const rest = m % 60;
    if (hrs >= 48) return `${Math.round(hrs / 24)} days`;
    return rest ? `${hrs} h ${rest} min` : `${hrs} h`;
  }

  function stat(label, value, sub) {
    return h("div.card.stat", h("i", label), h("b", { "data-n": Number(value) || 0 }, num(value)), sub ? h("span.note", sub) : null);
  }

  function bar(done, total, label) {
    const inner = h("div");
    const pct = total > 0 ? Math.min(100, (done / total) * 100) : 0;
    inner.style.width = `${pct.toFixed(1)}%`;
    return h("div.bar", { role: "progressbar", "aria-label": label || "Progress", "aria-valuemin": 0, "aria-valuemax": 100, "aria-valuenow": Math.round(pct) }, inner);
  }

  // A bar that moves without a number: the job runs, but how many items it
  // has in all isn't known.
  function busyBar(label) {
    return h("div.bar.busy", { role: "progressbar", "aria-label": label || "Working" }, h("div"));
  }

  // Settings > Server load: how much of the time the model jobs work. They
  // rest after each item for the remainder (see effort.py).
  const EFFORT = [
    ["full", "Full speed", "Siftar works without breaks, so jobs finish soonest."],
    ["half", "About half", "After each photo or video, Siftar rests for as long as it worked. Jobs take about twice as long."],
    ["quarter", "About a quarter", "After each photo or video, Siftar rests for three times as long as it worked. Jobs take about four times as long."],
  ];
  // The jobs it applies to: the ones where a model looks at each item.
  const LOOKS = ["score", "route", "learn", "ocr", "caption", "speech", "judge", "dup_videos"];

  // Where a running job is: a bar, "340 of 2,000 items", time left, and
  // whether it is still moving. Counts and times only.
  function progressBlock(j) {
    const p = j.progress || {};
    const W = S.status?.worker || {};
    const done = Number.isInteger(p.done) ? p.done : null;
    const total = Number.isInteger(p.total) && p.total > 0 ? p.total : null;
    const parts = [];
    if (j.state === "running") parts.push(total ? bar(done || 0, total, `${jobTitle(j)}, done so far`) : busyBar(`${jobTitle(j)} is working`));
    let text;
    if (done === null) text = j.state === "running" ? "Working." : "";
    else if (total) text = `${num(done)} of ${num(total)} items (${Math.min(100, Math.floor((done / total) * 100))}%)`;
    else text = `${num(done)} ${done === 1 ? "item" : "items"} so far`;
    if (j.state === "running" && total && done !== null) {
      const el = secsSince(p.since);
      const moved = done - (Number.isInteger(p.since_done) ? p.since_done : 0);
      if (el !== null && el >= 20 && moved > 0 && done < total) text += `, about ${span(((total - done) * el) / moved)} left`;
    }
    if ((j.state === "paused" || j.can_continue) && done !== null) text = `Stopped part way: ${text}.`;
    if (text) parts.push(h("p.prog.n", text));
    if (j.state === "running") {
      const quiet = secsSince(p.at || j.updated_at);
      let line;
      if (j.stopping) line = ["warn", "Stopping after the item it is on."];
      else if (W.state === "stopped") line = ["warn", `Siftar's worker stopped checking in ${span(secsSince(W.seen_at) || 0)} ago, so this job isn't moving. When the worker starts again, the job carries on from its last batch.`];
      else if (p.waiting === "service") line = ["warn", "Waiting for Immich to answer. Siftar tries again on its own."];
      else if (quiet !== null && quiet > 180) line = ["warn", `No progress for ${span(quiet)}. It may be on a big item, or loading a model.`];
      else if (quiet !== null) line = [null, quiet < 5 ? "Moving: last step just now." : `Moving: last step ${span(quiet)} ago.`];
      if (line) parts.push(h(line[0] ? "p.note.warn" : "p.note", line[1]));
      const load = EFFORT.find(([k]) => k === S.status?.effort);
      if (load && load[0] !== "full" && (LOOKS.includes(j.kind) || (j.auto && j.kind === "tag"))) {
        parts.push(h("p.note", `Rests between items, so it works ${load[1].toLowerCase()} of the time. `, h("a", { href: "#/settings" }, "Change server load")));
      }
    }
    return parts.length ? h("div.progress", ...parts) : null;
  }

  // Why a queued job hasn't started.
  function queueLine(j) {
    const W = S.status?.worker || {};
    if (j.turn && W.state !== "stopped") return h("p.note", `${reasonName("judge_turn")}.`);
    if (W.state === "stopped") return h("p.note.warn", `Queued, but Siftar's worker hasn't checked in for ${span(secsSince(W.seen_at) || 0)}. The job starts when the worker runs again.`);
    if (W.state === "unknown") return h("p.note", "Queued. It starts when Siftar's worker picks it up.");
    const tagging = j.kind === "transfer" && (j.picked_tags?.length || j.carried_tags)
      && (S.jobs || []).some((x) => ["pending", "running"].includes(x.state) && x.instance === j.source && ["inventory", "score", "tag"].includes(x.kind));
    if (tagging) return h("p.note", `Queued: starts once tagging on ${j.source} is done.`);
    const ahead = (S.jobs || []).filter((x) => x.state === "pending" && x.id < j.id).length;
    if ((W.jobs || []).length > 1) return h("p.note", ahead ? `Queued: starts after the running jobs and ${num(ahead)} more ${ahead === 1 ? "job" : "jobs"} ahead of it.` : "Queued: starts when a running job is done.");
    if (W.job && W.job !== j.id) {
      return h("p.note", ahead ? `Queued: starts after job #${W.job} and ${num(ahead)} more ${ahead === 1 ? "job" : "jobs"} ahead of it.` : `Queued: starts when job #${W.job} is done.`);
    }
    return h("p.note", ahead ? `Queued behind ${num(ahead)} ${ahead === 1 ? "job" : "jobs"}.` : "Queued: starts in a few seconds.");
  }

  function countRow(counts, keys, mode) {
    const row = h("div.counts.n");
    const list = keys || Object.keys(counts).filter((k) => typeof counts[k] === "number");
    for (const k of list) {
      if (counts[k] === undefined) continue;
      add(row, [h("span", countName(k, mode), nb(counts[k]))]);
    }
    return row;
  }

  function checkLine(state, lead, detail) {
    const bad = state === "tripped" || state === "err";
    const warn = state === "warn";
    const ic = icon(bad || warn ? "alert" : "check");
    ic.classList.add(bad ? "err" : warn ? "warn" : "ok");
    return h("div.check", ic, h("div", h("b", lead), detail ? h("div.note", detail) : null));
  }

  function errorLine(err, retry) {
    const msg = err instanceof ApiError ? err.plain : "Something went wrong on this page.";
    return h("div.error", { role: "alert" }, icon("alert"), h("span", msg),
      retry ? btn("Try again", { kind: "g", onclick: retry }) : null);
  }

  function skeleton(n = 3) {
    return Array.from({ length: n }, () => h("div.skel", { "aria-hidden": "true" }));
  }

  // A confirm dialog. Resolves true when the main button is pressed.
  // With typeToConfirm, the main button stays off until that exact text is typed.
  function confirmDialog({ title, body, ok, danger, extra, typeToConfirm }) {
    return new Promise((resolve) => {
      const d = h("dialog", { "aria-labelledby": "dlg-t" });
      const done = (v) => { d.close(); d.remove(); resolve(v); };
      const main = btn(ok, { kind: danger ? "x" : undefined, onclick: () => done(true) });
      let typed = null;
      if (typeToConfirm) {
        main.disabled = true;
        typed = h("input.in", { id: "dlg-typed", type: "text", autocomplete: "off", spellcheck: "false" });
        typed.addEventListener("input", () => { main.disabled = typed.value.trim() !== typeToConfirm; });
      }
      add(d, [
        h("h2", { id: "dlg-t" }, title),
        ...[].concat(body).map((p) => (p instanceof Node ? p : h("p.say", p))),
        extra || null,
        typed ? h("label.f", { for: "dlg-typed" }, `Type ${typeToConfirm} to confirm`, typed) : null,
        h("div.end", btn("Cancel", { kind: "g", onclick: () => done(false) }), main),
      ]);
      d.addEventListener("cancel", (e) => { e.preventDefault(); done(false); });
      document.body.appendChild(d);
      d.showModal();
      if (typed) typed.focus();
    });
  }

  // Run an action from a button: busy while it runs, a plain error after it.
  // The page's own refresh waits meanwhile, and leaves an error up long
  // enough to read.
  async function act(button, slot, fn) {
    button.disabled = true;
    slot.replaceChildren();
    S.acting += 1;
    S.actingAt = Date.now();
    try {
      await fn();
    } catch (e) {
      slot.replaceChildren(errorLine(e));
      S.holdUntil = Date.now() + ERROR_HOLD_MS;
    } finally {
      S.acting -= 1;
      button.disabled = false;
    }
  }

  // ------------------------------------------------------------------ state

  const S = {
    status: null, q: "", timer: null, route: "",
    jobs: null, jobsAt: 0, older: [], olderPage: 0, moreJobs: false, // the jobs list, and pages asked for with "Show older"
    acting: 0, actingAt: 0, holdUntil: 0, pressed: false, // what the quiet refresh must not disturb
    lostAt: 0, // when Siftar stopped answering this page
  };

  // Where an Immich server opens in this browser: its own setting, or else the
  // address Siftar uses. Every link into Immich starts with this.
  function immichUrl(id) {
    const i = (S.status?.instances || []).find((x) => x.id === id);
    return i ? i.open_url.replace(/\/+$/, "") : "";
  }

  function instanceId() {
    const ids = (S.status?.instances || []).map((i) => i.id);
    const saved = localStorage.getItem(INST);
    return ids.includes(saved) ? saved : ids[0] || "";
  }

  // ----------------------------------------------------------------- shell

  const NAV = [
    ["overview", "Overview", "home"],
    ["jobs", "Jobs", "list"],
    ["history", "History and undo", "undo"],
    "Library",
    ["photos", "Photos", "image"],
    ["rules", "Rules", "sliders"],
    ["transfers", "Transfers", "swap"],
    ["learned", "Your own tags", "spark"],
    ["tag-map", "Tag map", "map"],
    "System",
    ["models", "Models", "chip"],
    ["accuracy", "Accuracy", "target"],
    ["settings", "Settings", "gear"],
  ];

  let mainEl, sideEl, stripEl, safeEl, instEl, shadeEl, toastEl;

  // The menu on small screens slides in over a dimmed page.
  function drawer(open) {
    sideEl.classList.toggle("open", open);
    shadeEl.classList.toggle("open", open);
    document.querySelector(".menu-btn")?.setAttribute("aria-expanded", open ? "true" : "false");
  }

  // A short message at the bottom, for something that ended elsewhere. It
  // goes away by itself, but not while you are on it.
  function toast(text, action) {
    const t = h("div.toast", icon("check"), h("span", text), action || null,
      h("button.icon-btn.sm", { type: "button", "aria-label": "Close", onclick: () => t.remove() }, icon("x")));
    toastEl.replaceChildren(t);
    riseIn(t);
    const leave = () => {
      if (t.matches(":hover, :focus-within")) { setTimeout(leave, 2000); return; }
      fadeOut(t).then(() => t.remove());
    };
    setTimeout(leave, TOAST_MS);
  }

  // Say so when a real run ends while you are on another page.
  let watched = new Map();
  function watchJobs(list) {
    const was = watched;
    watched = new Map(list.map((j) => [j.id, j.state]));
    for (const j of list) {
      if (j.mode !== "live" || j.auto || j.state !== "done" || !["running", "pending"].includes(was.get(j.id))) continue;
      if (!WRITABLE.has(j.kind) && !["undo", "ai_change"].includes(j.kind)) continue;
      if (page() === "plan" && routeArgs()[0] === String(j.id)) continue;
      const did = j.kind === "undo" ? "" : changesOf(j);
      const name = j.move ? "Move to another server" : kindName(j.kind);
      toast(did ? `${name} is done: ${did}.` : `${name} is done.`,
        did ? linkBtn("Undo…", "#/history", "o") : null);
    }
  }

  function buildShell() {
    const app = document.getElementById("app");
    const search = h("input", {
      type: "search", placeholder: "Search jobs, rules and history", "aria-label": "Search",
      oninput: (e) => { S.q = e.target.value.trim().toLowerCase(); render(false); },
      onkeydown: (e) => {
        if (e.key === "Escape" && findBtn.getAttribute("aria-expanded") === "true") { finding(false); findBtn.focus(); }
        if (e.key !== "Enter") return;
        const n = Number(S.q.replace(/^#/, ""));
        if (Number.isInteger(n) && n > 0) location.hash = `#/plan/${n}`;
        else if (!["jobs", "history", "rules"].includes(page())) location.hash = "#/jobs";
      },
    });
    // On a phone, the search opens over the top bar. Closing it clears it, so
    // no list stays narrowed by words you can't see.
    const findBtn = h("button.icon-btn.find-btn", {
      type: "button", "aria-label": "Search", "aria-expanded": "false",
      onclick: () => finding(findBtn.getAttribute("aria-expanded") !== "true"),
    }, icon("search"));
    const finding = (on) => {
      document.querySelector(".top").classList.toggle("finding", on);
      findBtn.setAttribute("aria-expanded", String(on));
      findBtn.setAttribute("aria-label", on ? "Close search" : "Search");
      findBtn.replaceChildren(icon(on ? "x" : "search"));
      if (on) { search.focus(); return; }
      if (S.q) { search.value = S.q = ""; render(false); }
    };
    instEl = h("div.inst", { id: "inst" });
    sideEl = h("nav.side", { "aria-label": "Sections", "aria-live": "off" });
    for (const item of NAV) {
      if (typeof item === "string") add(sideEl, [h("small", item)]);
      else add(sideEl, [h("a", { href: `#/${item[0]}`, "data-p": item[0] }, icon(item[2]), item[1])]);
    }
    safeEl = h("div.safe", { "aria-label": "Safety" });
    add(sideEl, [safeEl]);
    sideEl.addEventListener("click", (e) => { if (e.target.closest("a")) drawer(false); });
    shadeEl = h("div.shade", { onclick: () => drawer(false) });
    stripEl = h("div.strip", { hidden: true, role: "status" });
    // Not a live region: it repaints every few seconds. Errors are alerts.
    mainEl = h("main", { id: "main", tabindex: "-1", "aria-live": "off" });
    app.replaceChildren(
      h("header.top",
        h("button.icon-btn.menu-btn", {
          type: "button", "aria-label": "Menu",
          "aria-expanded": "false", onclick: () => drawer(!sideEl.classList.contains("open")),
        }, icon("menu")),
        h("a.logo", { href: "#/overview", "aria-label": "Siftar" }, icon("sieve"), h("span", "Siftar")),
        h("label.search", icon("search"), search),
        h("div.end",
          findBtn,
          instEl,
          h("button.icon-btn", { id: "theme-btn", type: "button", onclick: () => {
            const dark = document.documentElement.classList.contains("dark");
            localStorage.setItem(THEME, dark ? "light" : "dark");
            applyTheme();
          } }),
          h("a.btn.o", { id: "immich-btn", "aria-label": "Open Immich", target: "_blank", rel: "noopener noreferrer", href: "#" },
            h("span.lbl", "Open Immich"), icon("out")),
          h("button.icon-btn", { type: "button", "aria-label": "Sign out", title: "Sign out", onclick: signOut },
            icon("logout")))),
      stripEl,
      h("div.body", sideEl, shadeEl, mainEl),
      toastEl = h("div.toasts", { role: "status" }));
    applyTheme();
  }

  function paintShell() {
    const st = S.status;
    if (!st) return;
    const cur = instanceId();
    paintSwitcher(st.instances, cur);
    const inst = st.instances.find((i) => i.id === cur);
    const ib = document.getElementById("immich-btn");
    ib.hidden = !inst;
    if (inst) ib.href = immichUrl(cur);

    // How many jobs run or wait, beside Jobs in the menu.
    const n = (st.jobs?.running || 0) + (st.jobs?.pending || 0) + (st.jobs?.paused || 0);
    const jobsLink = sideEl.querySelector('a[data-p="jobs"]');
    jobsLink.querySelector(".cnt")?.remove();
    if (n) add(jobsLink, [h("span.cnt.n", { title: `${num(n)} running or waiting` }, num(n))]);
    // The sieve sifts while a job runs, and stops when Siftar is paused.
    document.documentElement.classList.toggle("sifting", Boolean(st.worker?.job) && !st.paused);
    document.documentElement.classList.toggle("halted", Boolean(st.paused));

    for (const a of sideEl.querySelectorAll("a[data-p]")) {
      const on = a.dataset.p === page() || (page() === "teach" && a.dataset.p === "learned") || (["plan", "dry-runs"].includes(page()) && a.dataset.p === "jobs");
      a.classList.toggle("cur", on);
      if (on) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
    }

    const slot = h("div.slot");
    const toggle = st.paused_by_you
      ? btn("Resume", { kind: "o", icon: "play", onclick: (e) => act(e.currentTarget, slot, async () => { await api("resume", {}); await refresh(); }) })
      : btn("Pause everything", { kind: "x", icon: "pause", disabled: st.paused, onclick: (e) => act(e.currentTarget, slot, async () => { await api("pause", {}); await refresh(); }) });
    const state = st.paused_by_you ? "Paused by you" : st.paused ? "Paused: safety switch" : st.paused_jobs?.length ? `${one(st.paused_jobs.length, "job")} paused` : "All clear";
    const dot = h(st.paused || st.paused_jobs?.length ? "span.dot.warn" : "span.dot");
    swap(safeEl, [
      workerLine(st.worker),
      h("b", dot, state),
      h("span", `Up to ${num(st.write_cap_per_minute)} writes a minute, ${num(st.write_cap_per_run)} a run`),
      toggle, slot]);

    if (S.lostAt) {
      stripEl.hidden = false;
      swap(stripEl, [icon("alert"), h("span", `Can't reach Siftar. This page shows how things were at ${new Date(S.lostAt).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" })}. Trying again.`)]);
    } else if (st.paused) {
      stripEl.hidden = false;
      swap(stripEl, [icon("pause"),
        h("span", st.paused_by_you
          ? "Siftar is paused by you. Nothing will be written."
          : "Siftar is paused by a safety switch outside this page (a PAUSE file or setting)."),
        st.paused_by_you ? btn("Resume", { kind: "g", onclick: (e) => act(e.currentTarget, h("div"), async () => { await api("resume", {}); await refresh(); }) }) : null]);
    } else if (st.paused_jobs?.length && !["jobs", "plan"].includes(page())) {
      // On every other page: Jobs and the job's own page say more themselves.
      const [j, ...more] = st.paused_jobs;
      stripEl.hidden = false;
      swap(stripEl, [icon("alert"),
        h("span", more.length ? `${num(more.length + 1)} jobs are paused and wait for you.` : `Job #${j.id} is paused and waits for you: ${reasonOf(j)}.`),
        linkBtn("See why", more.length ? "#/jobs" : `#/plan/${j.id}`, "g")]);
    } else {
      stripEl.hidden = true;
      stripEl.replaceChildren();
    }
  }

  // Is Siftar's worker (the service that runs jobs) there, and busy?
  function workerState(W) {
    if (!W || W.state === "unknown") return ["muted", "Worker: not seen yet", "Siftar's worker hasn't checked in yet. Jobs wait in the queue until it does."];
    if (W.state === "stopped") return ["warn", "Worker not running", `Siftar's worker last checked in ${span(secsSince(W.seen_at) || 0)} ago. Jobs wait in the queue until it is running again.`];
    const many = (W.jobs || []).length;
    if (many > 1) return ["busy", `Working on ${num(many)} jobs`, W.queued ? `${num(W.queued)} more in the queue.` : "Nothing else in the queue."];
    if (W.job) return ["busy", `Working on job #${W.job}`, W.queued ? `${num(W.queued)} more in the queue.` : "Nothing else in the queue."];
    return ["ok", "Worker: idle", W.queued ? `${num(W.queued)} in the queue, starting now.` : "Ready. Nothing in the queue."];
  }

  function workerLine(W) {
    const [kind, label, title] = workerState(W);
    const dot = h(kind === "ok" ? "span.dot" : kind === "busy" ? "span.dot.busy" : `span.dot.${kind}`, { "aria-hidden": "true" });
    const inner = [dot, h("span", label)];
    return W && W.job
      ? h("a.wk", { href: (W.jobs || []).length > 1 ? "#/jobs" : `#/plan/${W.job}`, title }, ...inner)
      : h("span.wk", { title, class: kind === "warn" ? "wk warn" : "wk" }, ...inner);
  }

  // ------------------------------------------------------- server switcher
  //
  // A menu button, not a native <select>: the browser draws a select's list
  // itself, so it can't line up with the pill or follow the theme.

  const HEALTH = {
    ok: ["dot", "Reachable"],
    failing: ["dot warn", "Can't reach it right now"],
    unknown: ["dot muted", "Not checked lately"],
  };
  const healthOf = (i) => HEALTH[i.health] || HEALTH.unknown;

  function healthDot(i) {
    const [cls, label] = healthOf(i);
    return h("span", { class: cls, role: "img", "aria-label": label, title: label });
  }

  function paintSwitcher(list, cur) {
    const open = instEl.querySelector(".menu:not([hidden])") !== null;
    if (!list.length) {
      instEl.replaceChildren(h("a.btn.o", { href: "#/settings/servers" }, icon("plus"), h("span.lbl", "Add Immich server")));
      return;
    }
    const current = list.find((i) => i.id === cur) || list[0];
    const items = list.map((i) => h("button.mopt", {
      type: "button", role: "menuitemradio", "aria-checked": i.id === current.id ? "true" : "false",
      "data-id": i.id,
      onclick: () => choose(i.id),
    }, healthDot(i), h("span.nm", i.id), h("span.hl", healthOf(i)[1]), i.id === current.id ? icon("check") : h("span.ck")));
    const menu = h("div.menu", { role: "menu", "aria-label": "Immich servers", hidden: !open },
      h("div.mh", "Immich server"), ...items,
      h("div.sep"),
      h("a.mopt", { href: "#/settings/servers", role: "menuitem", onclick: () => closeMenu() }, icon("gear"), h("span.nm", "Manage servers")));
    const pillBtn = h("button.pillbtn", {
      type: "button", "aria-haspopup": "menu", "aria-expanded": open ? "true" : "false",
      "aria-label": `Immich server: ${current.id}. ${healthOf(current)[1]}.`,
      onclick: () => (menu.hidden ? openMenu() : closeMenu()),
      onkeydown: (e) => { if (e.key === "ArrowDown") { e.preventDefault(); openMenu(); } },
    }, healthDot(current), h("span.nm", current.id), icon("down"));
    menu.addEventListener("keydown", (e) => {
      const opts = [...menu.querySelectorAll(".mopt")];
      const at = opts.indexOf(document.activeElement);
      if (e.key === "ArrowDown") { e.preventDefault(); opts[(at + 1) % opts.length].focus(); }
      else if (e.key === "ArrowUp") { e.preventDefault(); opts[(at - 1 + opts.length) % opts.length].focus(); }
      else if (e.key === "Home") { e.preventDefault(); opts[0].focus(); }
      else if (e.key === "End") { e.preventDefault(); opts[opts.length - 1].focus(); }
      else if (e.key === "Escape") { e.preventDefault(); closeMenu(); pillBtn.focus(); }
      else if (e.key === "Tab") closeMenu();
    });
    instEl.replaceChildren(pillBtn, menu);

    function openMenu() {
      menu.hidden = false;
      pillBtn.setAttribute("aria-expanded", "true");
      (menu.querySelector('[aria-checked="true"]') || menu.querySelector(".mopt")).focus();
    }
    function choose(id) {
      localStorage.setItem(INST, id);
      closeMenu();
      pillBtn.focus();
      paintShell();
      render(true);
    }
  }

  function closeMenu() {
    const menu = instEl && instEl.querySelector(".menu");
    if (!menu || menu.hidden) return;
    menu.hidden = true;
    instEl.querySelector(".pillbtn")?.setAttribute("aria-expanded", "false");
  }

  document.addEventListener("click", (e) => {
    if (instEl && !instEl.contains(e.target)) closeMenu();
  });

  async function refresh() {
    try {
      S.status = await api("status");
      S.lostAt = 0;
      S.seenAt = Date.now();
    } catch (e) {
      if (e instanceof ApiError && e.code === "network" && mainEl) {
        S.lostAt = S.lostAt || S.seenAt || Date.now();
        paintShell();
      }
      throw e;
    }
    if (!mainEl) return;
    paintShell();
    await render(false);
    // Pages that don't list jobs still show how far one is in the tab, and
    // say when it is done.
    const open = [...watched.values()].some((x) => x === "running" || x === "pending");
    if ((S.status?.worker?.job || open) && Date.now() - S.jobsAt > POLL_BUSY_MS * 0.75) {
      await jobs().catch(() => null);
      paintTitle();
    }
  }

  // -------------------------------------------------------------- sign-in
  // First-run setup, sign-in (password, then a code if two-factor is on, or
  // a passkey) and sign-out. The page never stores a password or the session:
  // the session is an HttpOnly cookie, and a password typed during setup is
  // kept only until setup ends.

  const AUTH = { passkeys: false };

  const b64u = {
    enc(buf) {
      const bytes = new Uint8Array(buf instanceof ArrayBuffer ? buf : buf.buffer);
      let bin = "";
      for (const b of bytes) bin += String.fromCharCode(b);
      return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
    },
    dec(str) {
      const t = String(str).replace(/-/g, "+").replace(/_/g, "/");
      const bin = atob(t + "===".slice((t.length + 3) % 4));
      return Uint8Array.from(bin, (c) => c.charCodeAt(0));
    },
  };

  function passkeysHere(state) {
    return Boolean(state.passkeys_possible && window.PublicKeyCredential && navigator.credentials);
  }

  // One centred column, like Immich's sign-in page.
  function authScreen(...kids) {
    stopPolling();
    const app = document.getElementById("app");
    document.documentElement.classList.remove("sifting", "halted");
    document.title = "Siftar";
    app.replaceChildren(h("div.login", h("div.logo", icon("sieve"), "Siftar"), ...kids));
    applyTheme();
    const first = app.querySelector("input");
    if (first) first.focus();
  }

  function input(id, label, attrs, note) {
    const el = h("input.in", { id, ...attrs, "aria-describedby": note ? `${id}-note` : undefined });
    return {
      el,
      row: [h("label.f", { for: id }, label, el), note ? h("p.note", { id: `${id}-note` }, note) : null],
    };
  }

  // A form whose submit button stays off while its request runs, and shows
  // a fixed-words error under it.
  function authForm(label, kids, onsubmit) {
    const slot = h("div.slot");
    const submit = h("button.btn", { type: "submit" }, label);
    const form = h("form.stack", {
      onsubmit: async (e) => {
        e.preventDefault();
        submit.disabled = true;
        slot.replaceChildren();
        try {
          await onsubmit();
        } catch (err) {
          if (!(err instanceof ApiError && err.code === "unauthorised")) slot.replaceChildren(errorLine(err));
        } finally {
          submit.disabled = false;
        }
      },
    }, ...kids, submit, slot);
    return form;
  }

  async function boot() {
    let st;
    try {
      st = await api("auth/state");
    } catch (err) {
      authScreen(errorLine(err, boot));
      return;
    }
    AUTH.passkeys = passkeysHere(st);
    AUTH.reset = Boolean(st.reset_available);
    const reset = location.hash.match(/^#\/reset\/([A-Za-z0-9_-]{16,128})$/);
    if (reset) {
      // Keep the link's token in memory only, out of the address bar and history.
      history.replaceState(null, "", location.pathname + location.search);
      showResetFinish(reset[1]);
      return;
    }
    if (st.setup) showSetup();
    else if (st.step === "choose" || (st.signed_in && st.protection === "none")) showChoice();
    else if (st.signed_in) await enter();
    else if (st.step === "second") showSecond(st.methods || []);
    else showLogin(false);
  }

  async function enter(hash) {
    try {
      S.status = await api("status");
    } catch (err) {
      if (!(err instanceof ApiError && err.code === "unauthorised")) authScreen(errorLine(err, () => enter(hash)));
      return;
    }
    if (hash) location.hash = hash;
    start();
  }

  async function signOut() {
    try {
      await api("auth/logout", {});
    } catch { /* signed out on the server or not, this page forgets it */ }
    S.status = null;
    watched = new Map();
    showLogin(false);
  }

  // ------------------------------------------------------ first-run setup

  function showSetup() {
    const user = input("su-user", "Username", { type: "text", autocomplete: "username", required: true, maxlength: 64, spellcheck: "false" });
    const pw = input("su-pw", "Password", { type: "password", autocomplete: "new-password", required: true, minlength: 12 },
      "At least 12 characters. A few unrelated words work well.");
    const pw2 = input("su-pw2", "Password again", { type: "password", autocomplete: "new-password", required: true, minlength: 12 });
    const email = AUTH.reset
      ? input("su-email", "Email for password resets (optional)", { type: "email", autocomplete: "email", maxlength: 254, spellcheck: "false" },
        "If you forget your password, Siftar can send a reset link here.")
      : null;
    authScreen(
      h("h1", "Set up Siftar"),
      h("p.say", "Choose how you will sign in to this page. Siftar keeps only a scrambled copy (a hash) of your password, never the password itself."),
      authForm("Create account", [user.row, pw.row, pw2.row, email ? email.row : null], async () => {
        if (pw.el.value !== pw2.el.value) throw new ApiError("passwords_differ", 0);
        const body = { username: user.el.value, password: pw.el.value };
        if (email && email.el.value.trim()) body.email = email.el.value.trim();
        await api("auth/setup", body);
        AUTH.setupPassword = pw.el.value;
        showChoice();
      }));
  }

  // After the password, the owner picks a second check: a passkey, an
  // authenticator app, or both. Once picked, the steps can't be skipped. Also
  // shown after any sign-in while neither is set up (setup left half-done).
  function showChoice() {
    const finish = () => {
      AUTH.setupPassword = null;
      enter("#/settings/servers?first=1");
    };
    const pw = AUTH.setupPassword ? null : input("ch-pw", "Your password", { type: "password", autocomplete: "current-password", required: true },
      "Siftar asks for it again before adding a way to sign in.");
    const pick = (steps) => {
      if (pw) {
        if (!pw.el.value) { pw.el.reportValidity(); return; }
        AUTH.setupPassword = pw.el.value;
      }
      runSteps(steps, finish);
    };
    const noPasskey = !AUTH.passkeys;
    const option = (title, text, steps, ic, off) => h("button.choice", {
      type: "button", disabled: off, onclick: () => pick(steps),
    }, h("span.opt", ...ic.map(icon), h("span", h("b", title), h("span.note", text))));
    authScreen(
      h("h1", "One more check when you sign in"),
      h("p.say", "Besides your password, Siftar will ask for one more thing each time you sign in. Pick one, or both."),
      pw ? pw.row : null,
      h("div.stack",
        option("Passkey", "Your fingerprint, face, phone or security key. If you lose it, someone with access to the server has to reset sign-in.", ["passkey"], ["key"], noPasskey),
        option("Authenticator app", "A 6-digit code from an app on your phone.", ["app"], ["phone"], false),
        option("Both", "Either one works when you sign in.", ["passkey", "app"], ["key", "phone"], noPasskey)),
      noPasskey
        ? h("p.note", "Passkeys work only when this page is on https, or opened at localhost on the server itself. Choose the app now; you can add a passkey later in Settings.")
        : null);
  }

  // Runs the chosen setup steps in order, then finish().
  function runSteps(steps, finish) {
    const [first, ...rest] = steps;
    const next = () => (rest.length ? runSteps(rest, finish) : finish());
    if (first === "passkey") {
      authScreen(
        h("h1", "Add a passkey"),
        h("p.say", "Your browser will ask you to confirm with your fingerprint, face, phone or security key."),
        passkeyNameForm((name) => addPasskey(AUTH.setupPassword, name).then(next)),
        h("div.head", btn("Back", { kind: "g", onclick: showChoice })));
    } else {
      showAppSetup(AUTH.setupPassword, next, showChoice);
    }
  }

  function passkeyNameForm(onName) {
    const name = input(`pk-name-${Math.random().toString(36).slice(2, 8)}`, "Name for this passkey",
      { type: "text", value: "My passkey", maxlength: 64, required: true, autocomplete: "off" },
      "So you can tell your passkeys apart, for example \u201cLaptop\u201d or \u201cPhone\u201d.");
    return authForm("Add a passkey", [name.row], () => onName(name.el.value));
  }

  // Adds a passkey to the signed-in account (also used by Settings >
  // Security). Needs the password again. Resolves {id}; rejects with an
  // ApiError, code "passkey_cancelled" when the person backs out.
  async function addPasskey(password, name) {
    const begin = await api("auth/passkey/register/begin", { password });
    const pk = begin.publicKey;
    const opts = {
      ...pk,
      challenge: b64u.dec(pk.challenge),
      user: { ...pk.user, id: b64u.dec(pk.user.id) },
      excludeCredentials: (pk.excludeCredentials || []).map((c) => ({ ...c, id: b64u.dec(c.id) })),
    };
    let cred;
    try {
      cred = await navigator.credentials.create({ publicKey: opts });
    } catch {
      throw new ApiError("passkey_cancelled", 0);
    }
    const r = cred && cred.response;
    if (!r || typeof r.getPublicKey !== "function" || typeof r.getAuthenticatorData !== "function") {
      throw new ApiError("passkey_browser_old", 0);
    }
    const spki = r.getPublicKey();
    if (!spki) throw new ApiError("unsupported_key", 0);
    return api("auth/passkey/register/finish", {
      challenge_id: begin.challenge_id,
      name,
      id: b64u.enc(cred.rawId),
      clientDataJSON: b64u.enc(r.clientDataJSON),
      authenticatorData: b64u.enc(r.getAuthenticatorData()),
      publicKey: b64u.enc(spki),
      publicKeyAlgorithm: r.getPublicKeyAlgorithm(),
    });
  }

  // The QR code as squares, drawn here: the server sends only which squares
  // are dark. Always dark on white, so phones can read it in dark mode too.
  function qrSvg(rows) {
    const n = rows.length;
    const s = document.createElementNS(SVG, "svg");
    s.setAttribute("viewBox", `0 0 ${n} ${n}`);
    s.setAttribute("class", "qr");
    s.setAttribute("role", "img");
    s.setAttribute("aria-label", "QR code for your authenticator app");
    s.setAttribute("shape-rendering", "crispEdges");
    const bg = document.createElementNS(SVG, "rect");
    bg.setAttribute("width", n);
    bg.setAttribute("height", n);
    bg.setAttribute("fill", "#fff");
    s.appendChild(bg);
    let d = "";
    rows.forEach((row, y) => {
      for (let x = 0; x < row.length; x++) if (row[x] === "1") d += `M${x} ${y}h1v1h-1z`;
    });
    const p = document.createElementNS(SVG, "path");
    p.setAttribute("d", d);
    p.setAttribute("fill", "#000");
    s.appendChild(p);
    return s;
  }

  // Building blocks for setting up an authenticator app (also used by
  // Settings > Security). totpBegin resolves {secret, uri, qr}; totpKey
  // groups the secret for typing in by hand; totpEnable resolves the new
  // recovery codes. Both reject with an ApiError.
  async function totpBegin(password) {
    return api("auth/totp/begin", { password });
  }

  function totpKey(secret) {
    return String(secret).replace(/(.{4})/g, "$1 ").trim();
  }

  async function totpEnable(code) {
    const r = await api("auth/totp/enable", { code: String(code).replace(/\s/g, "") });
    return r.recovery_codes;
  }

  // Sets up an authenticator app: QR code, the key to type in by hand, then
  // one code to prove it works, then the recovery codes (shown once).
  async function showAppSetup(password, onDone, onBack) {
    let begin;
    try {
      begin = await totpBegin(password);
    } catch (err) {
      authScreen(h("h1", "Authenticator app"), errorLine(err), h("div.head", btn("Back", { kind: "g", onclick: onBack })));
      return;
    }
    const key = totpKey(begin.secret);
    const code = input("app-code", "6-digit code from the app", {
      type: "text", inputmode: "numeric", autocomplete: "one-time-code", pattern: "[0-9 ]{6,7}", maxlength: 7, required: true,
    });
    authScreen(
      h("h1", "Authenticator app"),
      h("p.say", "Scan this with an authenticator app on your phone (for example a password manager or any app that makes 6-digit codes)."),
      h("div.qr-box", qrSvg(begin.qr)),
      h("details", h("summary", "Can't scan it? Type this key instead"), h("p.key.n", key)),
      authForm("Turn on", [code.row], async () => {
        showRecoveryCodes(await totpEnable(code.el.value), onDone);
      }),
      h("div.head", btn("Back", { kind: "g", onclick: onBack })));
  }

  function showRecoveryCodes(codes, onDone) {
    const list = h("ol.codes.n", ...codes.map((c) => h("li", c)));
    const copied = h("span.note", { role: "status" });
    authScreen(
      h("h1", "Save your recovery codes"),
      h("p.say", "If you lose your phone, each of these codes lets you sign in once instead of a 6-digit code. Keep them somewhere safe, like a password manager. They won't be shown again."),
      list,
      h("div.head",
        btn("Copy codes", {
          kind: "g",
          onclick: async () => {
            try {
              await navigator.clipboard.writeText(codes.join("\n"));
              copied.textContent = "Copied.";
            } catch {
              copied.textContent = "Couldn't copy. Select them and copy by hand.";
            }
          },
        }),
        copied),
      h("div.head", btn("I've saved them", { onclick: onDone })));
  }

  // --------------------------------------------------------------- sign in

  function showLogin(expired) {
    S.status = null;
    const user = input("li-user", "Username", { type: "text", autocomplete: "username webauthn", required: true, spellcheck: "false" });
    const pw = input("li-pw", "Password", { type: "password", autocomplete: "current-password", required: true });
    const passkey = AUTH.passkeys ? passkeySignIn() : null;
    authScreen(
      h("h1", "Sign in"),
      expired ? h("div.error", { role: "alert" }, icon("alert"), "You were signed out. Sign in again.") : null,
      authForm("Sign in", [user.row, pw.row], async () => {
        const r = await api("auth/login", { username: user.el.value, password: pw.el.value });
        if (r.step === "second") showSecond(r.methods || []);
        else if (r.step === "choose") showChoice();
        else await enter();
      }),
      passkey ? [h("div.or", h("span", "or")), passkey] : null,
      AUTH.reset
        ? h("div.head", btn("Forgot password?", { kind: "g", onclick: showResetRequest }))
        : h("p.note", "Forgot your password? On the server, run siftar auth reset to set up again."));
  }

  // ------------------------------------------------------- forgot password

  function showResetRequest() {
    const email = input("rs-email", "Your email address", { type: "email", autocomplete: "email", required: true, maxlength: 254 });
    authScreen(
      h("h1", "Reset your password"),
      h("p.say", "If this address is the one on your Siftar account, a link to choose a new password is on its way. It works once, for 30 minutes."),
      authForm("Send link", [email.row], async () => {
        await api("auth/reset/request", { email: email.el.value.trim() });
        authScreen(
          h("h1", "Check your email"),
          h("p.say", "If that address is on your Siftar account, the link is in your inbox now. If nothing arrives, check spam, or ask whoever runs the server."),
          h("div.head", btn("Back to sign in", { kind: "g", onclick: () => showLogin(false) })));
      }),
      h("div.head", btn("Back", { kind: "g", onclick: () => showLogin(false) })));
  }

  function showResetFinish(token) {
    const pw = input("rf-pw", "New password", { type: "password", autocomplete: "new-password", required: true, minlength: 12 },
      "At least 12 characters.");
    const pw2 = input("rf-pw2", "New password again", { type: "password", autocomplete: "new-password", required: true, minlength: 12 });
    authScreen(
      h("h1", "Choose a new password"),
      h("p.say", "This signs you out everywhere. Your passkey or authenticator app stays as it is, and is still needed when you sign in."),
      authForm("Save new password", [pw.row, pw2.row], async () => {
        if (pw.el.value !== pw2.el.value) throw new ApiError("passwords_differ", 0);
        await api("auth/reset/finish", { token, password: pw.el.value });
        authScreen(
          h("h1", "Password changed"),
          h("p.say", "Sign in with your new password."),
          h("div.head", btn("Sign in", { onclick: () => showLogin(false) })));
      }));
  }

  function passkeySignIn() {
    const slot = h("div.slot");
    const b = btn("Sign in with a passkey", {
      kind: "g", icon: "key",
      onclick: async () => {
        b.disabled = true;
        slot.replaceChildren();
        try {
          const begin = await api("auth/passkey/login/begin", {});
          const pk = begin.publicKey;
          let cred;
          try {
            cred = await navigator.credentials.get({
              publicKey: { ...pk, challenge: b64u.dec(pk.challenge), allowCredentials: [] },
            });
          } catch {
            throw new ApiError("passkey_cancelled", 0);
          }
          const r = cred.response;
          await api("auth/passkey/login/finish", {
            challenge_id: begin.challenge_id,
            id: b64u.enc(cred.rawId),
            clientDataJSON: b64u.enc(r.clientDataJSON),
            authenticatorData: b64u.enc(r.authenticatorData),
            signature: b64u.enc(r.signature),
          });
          await enter();
        } catch (err) {
          slot.replaceChildren(errorLine(err));
        } finally {
          b.disabled = false;
        }
      },
    });
    return h("div.stack", b, slot);
  }

  // After the password: the code or the passkey, whichever the account has
  // (with "both", either one, and a switch between them).
  function showSecond(methods, want) {
    const app = methods.includes("app");
    const pk = methods.includes("passkey");
    if (pk && (want === "passkey" || !app)) showPasskeyStep(app ? () => showSecond(methods, "app") : null);
    else showCode(pk ? () => showSecond(methods, "passkey") : null);
  }

  function showPasskeyStep(useCode) {
    const slot = h("div.slot");
    const go = btn("Use my passkey", {
      icon: "key",
      disabled: !AUTH.passkeys,
      onclick: async () => {
        go.disabled = true;
        slot.replaceChildren();
        try {
          const begin = await api("auth/login/passkey/begin", {});
          const pk = begin.publicKey;
          let cred;
          try {
            cred = await navigator.credentials.get({
              publicKey: {
                ...pk,
                challenge: b64u.dec(pk.challenge),
                allowCredentials: (pk.allowCredentials || []).map((c) => ({ ...c, id: b64u.dec(c.id) })),
              },
            });
          } catch {
            throw new ApiError("passkey_cancelled", 0);
          }
          const r = cred.response;
          await api("auth/login/passkey/finish", {
            challenge_id: begin.challenge_id,
            id: b64u.enc(cred.rawId),
            clientDataJSON: b64u.enc(r.clientDataJSON),
            authenticatorData: b64u.enc(r.authenticatorData),
            signature: b64u.enc(r.signature),
          });
          await enter();
        } catch (err) {
          if (err instanceof ApiError && err.code === "start_again") {
            showLogin(false);
            return;
          }
          slot.replaceChildren(errorLine(err));
        } finally {
          go.disabled = !AUTH.passkeys;
        }
      },
    });
    authScreen(
      h("h1", "Confirm with your passkey"),
      h("p.say", "Your password was right. Now confirm it's you with your fingerprint, face, phone or security key."),
      AUTH.passkeys ? null : h("p.note", "Passkeys work only when this page is on https, or opened at localhost on the server itself."),
      h("div.stack", go, slot),
      h("div.head",
        useCode ? btn("Use a code instead", { kind: "g", onclick: useCode }) : null,
        btn("Back", { kind: "g", onclick: signOut })));
  }

  function showCode(usePasskey) {
    const code = input("li-code", "Code", {
      type: "text", inputmode: "numeric", autocomplete: "one-time-code", maxlength: 11, required: true, spellcheck: "false",
    }, "The 6-digit code from your authenticator app, or one of your recovery codes.");
    authScreen(
      h("h1", "Two-factor check"),
      authForm("Continue", [code.row], async () => {
        let r;
        try {
          r = await api("auth/login/totp", { code: code.el.value.replace(/\s/g, "") });
        } catch (err) {
          if (err instanceof ApiError && err.code === "start_again") {
            showLogin(false);
            return;
          }
          throw err;
        }
        if (typeof r.recovery_codes_left === "number") {
          authScreen(
            h("h1", "Recovery code used"),
            h("p.say", `That code won't work again. You have ${num(r.recovery_codes_left)} left. You can make new ones in Settings.`),
            h("div.head", btn("Continue", { onclick: () => enter() })));
        } else {
          await enter();
        }
      }),
      h("div.head",
        usePasskey ? btn("Use a passkey instead", { kind: "g", onclick: usePasskey }) : null,
        btn("Back", { kind: "g", onclick: signOut })));
  }

  // ---------------------------------------------------------------- routing

  function page() {
    return (location.hash.replace(/^#\/?/, "").split("/")[0]) || "overview";
  }

  function routeArgs() {
    return location.hash.replace(/^#\/?/, "").split("/").slice(1);
  }

  const SCREENS = {};
  const turn = turns();
  let shown = null; // the address the page last showed

  // Pages that move on their own. The others are mostly forms, so a refresh
  // leaves them alone while anything on them has the focus.
  const LIVE_PAGES = new Set(["overview", "jobs", "dry-runs", "plan", "history", "transfers"]);
  const typing = (el) => el.matches("textarea, select, input:not([type=checkbox]):not([type=radio])");

  // Put new content in place of old, and keep the keyboard focus on the same
  // button or link.
  function swap(el, content) {
    const next = add(h("div"), [content]);
    const key = (x) => `${x.tagName}|${x.id}|${x.getAttribute("href") || ""}|${x.textContent}`;
    const focusable = () => [...el.querySelectorAll("a, button, input")];
    const at = document.activeElement;
    let want = null;
    if (at && at !== el && el.contains(at)) {
      const twins = focusable().filter((x) => key(x) === key(at));
      want = [key(at), twins.indexOf(at)];
    }
    update(el, next);
    if (want && !el.contains(document.activeElement)) focusable().filter((x) => key(x) === want[0])[want[1]]?.focus({ preventScroll: true });
  }

  // Where each entry in the browser's history was scrolled to, for Back.
  const places = new Map();
  let place = "";
  history.scrollRestoration = "manual";
  document.addEventListener("scroll", () => { if (place) places.set(place, window.scrollY); }, { passive: true });

  // The page is ready: go to where it was scrolled before, or to the top.
  function arrive() {
    place = history.state?.siftar || "";
    if (!place) {
      place = `p${Date.now()}`;
      history.replaceState({ siftar: place }, "");
    }
    window.scrollTo(0, places.get(place) || 0);
  }

  // The browser tab says which page this is, and how far a job is. It ends up
  // in the browser's history, so it never holds a tag or an album name.
  function tabName() {
    const [id] = routeArgs();
    if (page() === "plan" && /^\d+$/.test(id || "")) return `Job #${id} · Siftar`;
    const nav = NAV.find((x) => x[0] === ({ "dry-runs": "jobs", teach: "learned" }[page()] || page()));
    return nav ? `${nav[1]} · Siftar` : "Siftar";
  }
  function paintTitle() {
    const j = (S.jobs || []).find((x) => x.state === "running" && x.id === S.status?.worker?.job);
    const p = (j && j.progress) || {};
    const how = S.status?.paused ? "Paused · " : p.total ? `${Math.min(100, Math.floor(((p.done || 0) / p.total) * 100))}% · ` : "";
    document.title = how + tabName();
  }

  // full = true on navigation; false for a quiet refresh.
  async function render(full) {
    if (!mainEl) return;
    const p = SCREENS[page()] ? page() : "overview";
    if (!full) {
      // Don't pull the page out from under someone using it.
      if (document.querySelector("dialog[open]")) return;
      // The marking screen moves on by itself, picture by picture.
      if (p === "teach" || (p === "accuracy" && routeArgs()[0] === "mark")) return;
      // Settings is mostly forms and changes only when you change it. The
      // tag map and Photos refresh themselves.
      if (["settings", "tag-map", "photos"].includes(p)) return;
      const at = document.activeElement;
      if (at && at !== mainEl && mainEl.contains(at) && (!LIVE_PAGES.has(p) || typing(at))) return;
    }
    const t = turn.take(full);
    if (!t) return;
    // The page before stays until this one is ready. Grey blocks only show if
    // that takes long enough to notice.
    let slow = 0;
    if (full) {
      place = "";
      slow = setTimeout(() => { if (turn.mine(t) && mainEl) mainEl.replaceChildren(...skeleton()); }, SLOW_MS);
    }
    let out;
    let again = false;
    try {
      out = await SCREENS[p](...routeArgs());
    } catch (e) {
      if (e instanceof ApiError && e.code === "unauthorised") return;
      out = [h("div.head", h("h1", "Couldn't load this page")), errorLine(e, () => render(true))];
    } finally {
      clearTimeout(slow);
      again = turn.done(t);
    }
    if (!turn.mine(t) || !mainEl) return; // a newer render won, or signed out
    if (full) {
      mainEl.replaceChildren(...[].concat(out).filter(Boolean));
      paintTitle();
      arrive();
      if (shown !== location.hash) riseIn(mainEl, 6, 170);
      shown = location.hash;
      mainEl.focus({ preventScroll: true });
      if (again) render(false);
      return;
    }
    // Mid-click, or a dialog opened while this loaded: the next tick does it.
    if (S.pressed || document.querySelector("dialog[open]")) return;
    swap(mainEl, out);
    paintTitle();
  }

  function head(title, ...actions) {
    return h("div.head", h("h1", title), actions.length ? h("div.end", ...actions) : null);
  }

  // A heading whose button knows nothing but the page it is on, so it can stay.
  function steadyHead(title, ...actions) {
    const el = head(title, ...actions);
    el.dataset.k = "head";
    el.dataset.v = "";
    return el;
  }

  // A head whose buttons stay under the thumb on a phone, once one is ready.
  function headBar(title, ...actions) {
    const el = head(title, ...actions);
    el.classList.add("plan-head");
    return el;
  }

  const matches = (...texts) => !S.q || texts.join(" ").toLowerCase().includes(S.q);

  // --------------------------------------------------------- job card parts

  // The jobs that start by themselves on new uploads.
  const autoName = (kind) => (kind === "reorganize" ? "Sort new uploads" : "Tag new uploads");

  function jobTitle(j) {
    if (j.auto) return `${autoName(j.kind)} #${j.id}`;
    if (j.kind === "score" && j.model) return `Look at photos with ${j.model} #${j.id}`;
    if (j.asks) return `${j.kind === "piles" ? "Get pictures of a pile" : "Get pictures for your own tag"} #${j.id}`;
    return `${j.move ? "Move to another server" : kindName(j.kind)} #${j.id}`;
  }

  const MAIN_COUNTS = ["assets_ok", "assets_changed", "assets_unchanged", "assets_failed", "assets_parked", "tags_added", "tags_removed", "album_adds", "fields_set", "assets_scored", "assets_sorted", "assets_skipped_other_style", "to_copy", "already_there", "copied", "to_move", "moved", "to_trash", "trashed", "stacks_to_make", "stacks_made"];

  // Kinds whose dry run can be written for real. The rest only look (check
  // the library, test a model, sort by style, learn a tag): they keep their
  // results in Siftar and change nothing in Immich.
  const WRITABLE = new Set(["tag", "reorganize", "transfer", "ocr", "caption", "speech", "judge", "fix"]);
  const LOOK_ONLY = {
    inventory: "Finding photos only reads the library. Siftar now knows which items are there, for the other jobs.",
    score: "What the model saw is kept in Siftar's own database. Nothing changes in Immich. The preview of the tags uses it next.",
    route: "Sorting by style is kept in Siftar's own database and changes nothing in Immich. Models and rules can use the styles.",
    tag_map: "Counting reads the scores Siftar already has and changes nothing in Immich. The Tag map page shows the numbers.",
    learn: "Learning a tag is kept in Siftar. Switch it on in Your own tags.",
    piles: "Finding piles is kept in Siftar and changes nothing in Immich. Look at them in Your own tags.",
    dup_videos: "Looking for duplicate videos is kept in Siftar and changes nothing in Immich. See what it found on the Rules page.",
    check: "This job only gets pictures ready for you to look at. Go to Accuracy to answer.",
    model_switch: "Switching a model's version changes Siftar only.",
    model_delete: "Deleting a model removes its files from your server and changes nothing in Immich.",
  };
  const lookOnly = (j) => (j.asks ? "This job only gets pictures ready. Look at them in Your own tags." : LOOK_ONLY[j.kind]);
  const looksOnly = (j) => !["undo", "ai_change"].includes(j.kind) && !WRITABLE.has(j.kind);

  // Nothing for a finished dry run to write.
  function nothingToWrite(j) {
    const c = j.counts || {};
    if (j.kind === "reorganize") return !(c.assets_changed || c.stacks_to_make || c.items_to_merge || c.albums_to_adopt || c.albums_to_rename);
    if (j.kind === "transfer") return !(c.to_copy || c.to_move || (c.already_there && j.into) || c.tags_added || c.tags_removed);
    if (["ocr", "caption", "speech"].includes(j.kind)) return !(c.blocks_added || c.blocks_replaced || c.blocks_removed || c.assets_safety_skipped);
    if (j.kind === "judge") return !(c.pictures_judged || c.pictures_held);
    return !(c.tags_added || c.tags_removed);
  }

  // A finished dry run you can still write: the next step is yours.
  function readyToWrite(j) {
    if (j.dismissed) return false;
    if (j.kind === "undo") {
      return j.mode === "dry_run" && j.state === "done" && !j.replaced && !j.undone && undoParts(j.counts || {}) !== "changes nothing";
    }
    return j.mode === "dry_run" && j.state === "done" && WRITABLE.has(j.kind) && !j.replaced
      && !(j.written_as && (j.written_as.state !== "failed" || j.written_as.reason === "operator")) && !nothingToWrite(j);
  }

  // Paused jobs where Continue would only stop again: say what to do instead.
  function continueHelp(j) {
    if (j.reason === "rules_changed" && j.kind === "dup_videos") return "Your models, tag mapping or Leave alone list changed after it began, so the rest wouldn't match the first part. Stop this job, then press Search again on the Rules page.";
    if (j.reason === "rules_changed") return j.mode === "dry_run" ? "What it goes by (its settings, models, scores, tags or the Leave alone list) changed after it began, so the rest wouldn't match the first part. Start a new dry run."
      : "The tag mapping, rules, models or Leave alone list changed since its dry run, or that dry run is too long ago. Start a new dry run to see what they would do now.";
    if (j.reason === "operator") return "What this job needs was switched off while it ran. Switch it on again, then start a new dry run.";
    if (j.reason === "caption_answers") return "The model gave several answers in a row that Siftar couldn't use. Those pictures got no description and are tried again later. Try a new dry run; if it stops again, switch the model off.";
    if (j.reason === "judge_answers") return "The model gave several answers in a row that Siftar couldn't use, or failed its test on generated shapes. Nothing was changed. Try a new dry run; if it stops again, switch this model off.";
    if (j.reason === "same_tag" && j.kind !== "tag") return "The same text would go on nearly every item, which usually means the model is off. Check the model, then start a new dry run.";
    if (j.reason === "same_tag" && j.runaway === "out") return j.auto ? "You left that tag out, so what this batch would write has changed. Stop it, start a new dry run of Tag photos, then approve that in Tag new uploads."
      : "You left that tag out, so what this job would write has changed. Start a new dry run.";
    if (j.reason === "same_tag" && j.mode === "live" && !j.auto && !j.runaway) return "One tag would go on nearly every item, which can mean that a model or the tag mapping is off. Start a new dry run: it names the tag and asks you about it.";
    return null;
  }

  // What each pause means and what to do about it, for the pauses where going
  // on is possible. continueHelp has the others; between them they cover every reason.
  const IMMICH_SERVERS = "Settings > Immich servers";
  const LOG_HINT = "docker compose logs --tail 50 siftar";
  const PAUSE_HELP = {
    kill_switch: "Everything was paused while this job ran. Resume Siftar, then continue the job. If it pauses again although this page says Siftar isn't paused, SIFTAR_PAUSE is set for the siftar service on the server: take it out and start the service again.",
    run_cap: "This is a checkpoint, not a fault: a real run stops after a set number of writes, so you can look at the result in Immich first. Continue does the next part.",
    same_tag: "One tag would go on nearly every item. That can be right for a library or a batch of similar photos. Open the job to see which tag it is and say whether it's right, then continue. If it isn't right, check the model and the tag mapping.",
    shift: "Far more of the tags already in Immich would change than usual, often because a model or the tag mapping changed. Continue only if you expect that.",
    breaker: "Immich didn't answer, or answered with errors, for about half an hour. Check that Immich is running and that Siftar's server can reach it, then continue.",
    unreadable_items: "Immich itself answers, but it couldn't deliver many items in a row. Check that Immich can reach its photo storage, and that those items open in Immich. Continue goes on after them, and Siftar tries them again later.",
    waiting_for_key: `Immich turned Siftar's key down, or Siftar can't read it. The key may be deleted, or miss a permission this job needs. Save a working key in ${IMMICH_SERVERS}, then continue. Until then it pauses again.`,
    identity_changed: `The Immich server isn't as Siftar noted it: its version changed, or the account the key belongs to. Continue checks it again.`,
    siftar_fault: `Siftar's worker was cut off several times at the same place in this job, so it stopped trying. Often the server ran out of memory while a model worked. Continue tries the same place again. If it pauses again, the worker's log says more: run ${LOG_HINT} on the server. It holds no names or photo details.`,
    confirm_large: "The rules would change a large part of the library. Look at the dry run again, and continue only if that is what you want.",
    rule_jump: "One rule matches far more new uploads than it usually does. Check that rule before you continue.",
    rule_facts: "A rule asks for something Immich doesn't tell Siftar (any more), and nothing was changed for lack of an answer. If the rule names a person, Immich shows no photos of them: they may have been removed or merged into someone else, or Immich is recognising faces again. If Immich has to finish that, or Siftar's key needs another permission, continue once that is done. If you change the rule, start a new dry run.",
    rule_drop: "One rule lost more than half of what it matched last time. Check that rule before you continue.",
    target_space: "The server it copies to is nearly out of disk space. Free some space there, then continue. Until then it pauses again.",
    destructive_cap: "It reached the limit for removals in one run, so you can check them first. Continue does the next part.",
    trash_off: "These rules move items to the trash, and that is turned off in Siftar's settings file. Turn on allow_trash there, then continue. Or change the rules and start a new dry run.",
    night_window: "Nothing to do: it goes on by itself in the next night window.",
    captioner_not_ready: "The service that runs the describing model doesn't answer. Start the captioner on the server, then continue. Until then it pauses again.",
    judge_turn: "Nothing to do: it goes on by itself when the other jobs are done.",
    judge_holds: "The second opinion stopped far more pictures than expected. Read the numbers before you continue.",
    leave_alone: "Siftar couldn't read the albums, people or tags on your Leave alone list, so it changes nothing. Check the list in Settings, and that Siftar's key may read photos, albums and tags, then continue. Until then it pauses again.",
    whisper_missing: "This Siftar image can't listen to speech. Use an image that has the speech tools, then continue. Until then it pauses again.",
  };
  // Paused after an Immich update that one press on the job can accept.
  const canAccept = (j) => !!(j.immich?.account && j.immich.tested);

  // For identity_changed, once Siftar knows what is different.
  function immichHelp(j) {
    const x = j.immich;
    if (!x) return null;
    if (x.accepted) return `Siftar now knows that ${x.instance} has Immich ${x.new}. Nothing more to accept: press Continue, and the job goes on from where it was.`;
    if (!x.account) return `Siftar's key for ${x.instance} now belongs to a different Immich account, so Siftar stopped before it touched the wrong library. Check the address and the key in ${IMMICH_SERVERS}. If you changed the account on purpose, press Edit, Test connection and Save there, then continue.`;
    const both = `Immich on ${x.instance} is now version ${x.new}; Siftar knew ${x.old}. The account is the same.`;
    return x.tested ? `${both} Accept the new version, and the job goes on from where it was.`
      : `${both} This Siftar version isn't tested with Immich ${x.new}, so look for a Siftar update first. To go on anyway, press Edit, Test connection and Save in ${IMMICH_SERVERS}, then continue.`;
  }

  // One press after an Immich update: the worker asks the server again, and only
  // the version named on the button is accepted. Then the job goes on.
  function acceptAndContinue(j, run) {
    const x = j.immich;
    return run(`Accept Immich ${x.new} and continue`, {
      icon: "play", disabled: S.status?.paused, title: S.status?.paused ? "Resume Siftar first (Pause everything is on)." : undefined,
    }, async () => {
      const res = await runCheck({ name: x.instance });
      if (res.state === "waiting") throw new ApiError("check_waiting", 0);
      if (res.state !== "ok") throw new ApiError("check_not_passed", 0);
      if (!res.same?.account) throw new ApiError("new_account_here", 0);
      if (!res.same.version) {
        if (res.server_version !== x.new) throw new ApiError("version_moved", 0);
        const done = await acceptVersion(x.instance, res, [j.id]);
        if (done.jobs.includes(j.id)) return;
        throw new ApiError("job_waits", 0);
      }
      await api(`jobs/${j.id}/continue`, {});
    });
  }

  // Stops that are part of the plan: pausing again after Continue is normal.
  const CHECKPOINTS = ["run_cap", "destructive_cap", "night_window", "judge_turn", "kill_switch"];

  // The line under a paused job: what happened and what to do.
  function pauseHelp(j) {
    if (j.state !== "paused") return null;
    if (j.reason === "same_tag" && j.kind === "tag" && j.mode === "dry_run") return "An older version of Siftar stopped this dry run because one tag would go on nearly every item. Continue it: it now goes on to the end, then names the tag and asks you about it.";
    if (j.reason === "same_tag" && j.runaway === "right") return "You said the tag is right, so it won't stop this job again. Continue goes on from where it was.";
    const text = continueHelp(j) || immichHelp(j) || PAUSE_HELP[j.reason] || "";
    return j.paused_again && !j.immich?.accepted && !CHECKPOINTS.includes(j.reason) ? `You continued this job before, and it is paused again. ${text}` : text;
  }

  // These go on by themselves, and only then: Continue would just pause them again.
  const BY_ITSELF = ["night_window", "judge_turn"];

  // Where to put it right, if that is on this page.
  const PAUSE_FIX = {
    waiting_for_key: ["Immich servers", "#/settings/servers"],
    identity_changed: ["Immich servers", "#/settings/servers"],
    leave_alone: ["Leave alone", "#/settings/leave"],
    rule_facts: ["Rules", "#/rules"],
  };
  const fixButton = (j) => (j.state === "paused" && PAUSE_FIX[j.reason] && !canAccept(j) ? linkBtn(...PAUSE_FIX[j.reason], "o") : null);

  function holdsBody(j) {
    const c = j.counts || {};
    return [`It stopped ${num(c.pictures_held)} of ${num((c.pictures_held || 0) + (c.pictures_judged || 0))} pictures because it saw, or couldn't rule out, someone under 18. A stopped picture gets no Siftar tags or text, for good.`,
      "Those stay stopped either way. If you continue, it goes on with the same rule, and this check won't stop the job again."];
  }

  function continueButton(j, run) {
    if (canAccept(j)) return acceptAndContinue(j, run);
    const needsOk = ["confirm_large", "shift", "destructive_cap", "judge_holds", "rule_drop", "rule_jump"].includes(j.reason)
      || (j.auto && j.reason === "same_tag" && j.runaway !== "right");
    const killed = j.reason === "kill_switch" && S.status?.paused;
    if (j.runaway === "ask" && !j.auto) return run("Continue", { icon: "play", disabled: true, title: "First say whether the tag is right." }, async () => {});
    return run(needsOk ? "Confirm and continue" : "Continue", {
      icon: "play", disabled: killed, title: killed ? "Resume Siftar first (Pause everything is on)." : undefined,
    }, async () => {
      if (needsOk) {
        const yes = await confirmDialog({
          title: "Continue this job?",
          body: j.reason === "judge_holds" ? holdsBody(j)
            : [`${reasonOf(j)}. ${j.reason === "rule_drop" ? "That can be right, for example after you sorted photos into your own albums. It can also mean that Immich is recognising faces again: then stop here and run the rules when it is done. " : ""}Continuing writes the rest of ${jobTitle(j)} on ${j.instance}.`],
          ok: "Continue",
        });
        if (!yes) return;
      }
      await api(`jobs/${j.id}/continue`, { confirm: needsOk });
    });
  }

  // A job you stopped, on from where it was. Moves and trash rules ask for the
  // server's name again, as when they were written.
  function carryOnButton(j, run) {
    const killed = S.status?.paused;
    return run("Continue", {
      icon: "play", disabled: killed, title: killed ? "Resume Siftar first (Pause everything is on)." : undefined,
    }, async () => {
      const named = j.mode === "live" && (j.move || j.trash);
      if (j.mode === "live") {
        const yes = await confirmDialog({
          title: `Continue ${jobTitle(j)}?`,
          body: [`It writes the rest to ${j.instance}, from where you stopped it. You can undo all of it from History.`],
          ok: "Continue",
          danger: named,
          typeToConfirm: named ? j.instance : undefined,
        });
        if (!yes) return;
      }
      await api(`jobs/${j.id}/continue`, named ? { confirm_target: j.instance } : {});
    });
  }

  // Jobs that keep their place when you stop them (see carry_on.py).
  const KEEPS_PLACE = ["score", "route", "tag", "reorganize", "transfer", "ocr", "caption", "speech", "judge", "piles", "dup_videos"];
  const laterLine = (j) => (KEEPS_PLACE.includes(j.kind) && !j.auto ? " You can continue it later from where it was, also after an update." : "");

  // A new dry run of the same kind, on the same server (for a job that
  // waits because things changed since its own dry run).
  const AGAIN = { tag: "tag", reorganize: "rules", ocr: "ocr", caption: "caption", speech: "speech", judge: "judge" };

  function againButton(j, slot) {
    const kind = AGAIN[j.kind];
    if (!kind || j.auto) return null;
    const b = btn("New dry run", { icon: "flask" });
    b.addEventListener("click", () => act(b, slot, async () => {
      const r = await api("jobs", { kind, instance: j.instance, ...(j.model ? { model: j.model } : {}) });
      location.hash = `#/plan/${r.job}`;
    }));
    return b;
  }

  function stopButton(j, run) {
    if (j.state === "running" && j.stopping) return null;
    const running = j.state === "running";
    return run(running ? "Stop…" : "Stop", { kind: "g", icon: "stop" }, async () => {
      if (running) {
        const yes = await confirmDialog({
          title: `Stop ${jobTitle(j)}?`,
          body: [j.mode === "live"
            ? `It stops after the item it is on. What it has written so far stays, and you can undo it from History.${laterLine(j)}`
            : `It stops after the item it is on. Nothing has been written: ${looksOnly(j) ? "it only looks" : "it's a dry run"}.${laterLine(j)}`],
          ok: "Stop it",
        });
        if (!yes) return;
      }
      await api(`jobs/${j.id}/stop`, {});
    });
  }

  // Puts a finished dry run aside without writing it. It stays in the list and
  // Put back takes it back, so this asks nothing.
  function dismissButton(id, run) {
    return run("Dismiss", { kind: "g", icon: "x", title: "Put this dry run aside. Nothing is written." }, () => api(`jobs/${id}/dismiss`, {}));
  }

  // A transfer's dry run that has no real run can be deleted for good.
  const canDelete = (j) => j.kind === "transfer" && j.mode === "dry_run" && !j.written_as && !["pending", "running"].includes(j.state);

  function deleteButton(j, slot, after) {
    const b = btn("Delete…", { kind: "g", icon: "trash" });
    b.addEventListener("click", () => act(b, slot, async () => {
      const yes = await confirmDialog({
        title: `Delete dry run #${j.id}?`,
        body: [`It goes from Siftar for good. Nothing was ${j.move ? "moved" : "copied"}, and no photos are touched on ${j.source} or ${j.instance}.`],
        ok: "Delete it",
        danger: true,
      });
      if (!yes) return;
      await api(`jobs/${j.id}/delete`, {});
      // The older pages begin one job later now.
      S.older = [];
      S.olderPage = 0;
      toast(`Dry run #${j.id} is deleted.`);
      await after();
    }));
    return b;
  }

  // The dry run and real run of one change, linked both ways.
  function pairLine(j) {
    if (j.mode === "dry_run" && j.written_as) {
      const w = j.written_as;
      if (w.state === "failed") {
        return h("p.note", "Its real run, ", h("a", { href: `#/plan/${w.id}` }, `job #${w.id}`),
          w.reason === "operator" ? ", was stopped by you part way." : ", didn't finish.",
          j.dismissed ? "" : w.can_continue ? " Open it to continue, or write this dry run again." : " You can write this dry run again.");
      }
      const st = w.state === "pending" ? "queued" : w.state;
      return h("p.note", "Written for real as ", h("a", { href: `#/plan/${w.id}` }, `job #${w.id}`), ` (${st}).`);
    }
    if (j.mode === "live" && j.from_job) {
      return h("p.note", "From ", h("a", { href: `#/plan/${j.from_job}` }, `dry run #${j.from_job}`), ".");
    }
    return null;
  }

  // The progress line counts items; the saved counts lag behind it.
  const keysFor = (j) => (j.progress && (["running", "paused"].includes(j.state) || j.can_continue) ? MAIN_COUNTS.filter((k) => k !== "assets_ok") : MAIN_COUNTS);
  // Jobs that only look have done what they count, whatever their mode says.
  const modeOf = (j) => (looksOnly(j) ? undefined : j.mode);

  // What happens next, in one line, for a finished job.
  function nextLine(j) {
    if (j.state !== "done") return null;
    if (looksOnly(j)) return h("p.note", lookOnly(j) || "This job only looks. There is nothing to write.");
    if (j.mode !== "dry_run") return null;
    if (j.dismissed) return h("p.note", j.written_as ? "You dismissed this dry run." : "You dismissed this dry run. Nothing from it was written.");
    if (j.kind === "ai_change") return h("p.note", "You answer it in ", h("a", { href: "#/settings/ai" }, "Settings > AI access"), ".");
    if (readyToWrite(j)) return h("p.note.next", `Next: review it, then ${j.kind === "undo" ? "Undo" : "Write"} for real.`);
    if (j.kind === "undo" && j.undone) return h("p.note", "Undone for real as ", h("a", { href: `#/plan/${j.undone}` }, `job #${j.undone}`), ".");
    if (j.written_as) return null;
    if (j.replaced) return h("p.note", "A newer dry run, ", h("a", { href: `#/plan/${j.replaced}` }, `#${j.replaced}`), ", took its place.");
    if (nothingToWrite(j)) return h("p.note", "Nothing would change, so there is nothing to write.");
    return null;
  }

  // Everything the buttons of a job act on or quote. Its counts and reason
  // stay as they are until it moves on, and then updated_at is new.
  const jobNow = (j) => [j.state, j.reason || "", j.paused_again ? "again" : "", j.can_continue ? "can" : j.no_continue || "", j.dismissed ? "dismissed" : "", j.runaway || "", j.state === "running" ? "" : j.updated_at, j.immich ? `${j.immich.instance} ${j.immich.old} ${j.immich.new} ${j.immich.account} ${j.immich.accepted}` : ""].join(" ");

  const one = (n, word) => `${num(n)} ${Number(n) === 1 ? word : `${word}s`}`;

  // What a job changes in Immich, from its counts: how each count is called
  // after a real run and in a dry run, and what it did or would do.
  const CHANGES = [
    ["tags_added", "tags_added", "tag", "added", "to add"],
    ["tags_removed", "tags_removed", "tag", "removed", "to remove"],
    ["trashed", "to_trash", "item", "moved to the trash", "to move to the trash"],
    ["moved", "to_move", "item", "moved", "to move"],
    ["copied", "to_copy", "item", "copied", "to copy"],
    ["album_adds", "album_adds", "", "added to albums", "to add to albums"],
    ["album_removes", "album_removes", "", "taken out of albums", "to take out of albums"],
    ["items_merged", "items_to_merge", "", "moved in merged albums", "to move in merged albums"],
    ["albums_renamed", "albums_to_rename", "album", "renamed", "to rename"],
    ["albums_adopted", "albums_to_adopt", "album", "handed to Siftar", "to hand to Siftar"],
    ["stacks_made", "stacks_to_make", "stack", "made", "to make"],
    ["dup_stacks_made", "dup_stacks_to_make", "duplicate stack", "made", "to make"],
    ["fields_set", "fields_set", "detail", "set", "to set"],
    ["fields_restored", "fields_restored", "detail", "put back", "to put back"],
    ["blocks_added", "blocks_added", "text", "added", "to add"],
    ["blocks_replaced", "blocks_replaced", "text", "updated", "to update"],
    ["blocks_removed", "blocks_removed", "text", "taken out", "to take out"],
  ];

  // Counts of things taken away, not added.
  const LEAVES = new Set(["tags_removed", "trashed", "album_removes", "blocks_removed"]);

  // The first three that aren't zero are enough here; the job's page has all.
  function changesOf(j) {
    const c = j.counts || {};
    const did = j.mode === "live";
    const at = did ? 0 : 1;
    return CHANGES.filter((x) => c[x[at]] && !(x[0] === "copied" && (c.moved || c.to_move))).slice(0, 3)
      .map((x) => `${x[2] ? one(c[x[at]], x[2]) : num(c[x[at]])} ${did ? x[3] : x[4]}`).join(", ");
  }

  // What any finished job came to, in a few words.
  function outcome(j) {
    const c = j.counts || {};
    switch (j.kind) {
      case "inventory": return `${items(c.assets_ok || 0)} found`;
      case "score": return `${items(c.assets_scored || 0)} looked at`;
      case "route": return `${items(c.assets_sorted || 0)} sorted by style`;
      case "judge": return `${one(c.pictures_judged || 0, "picture")} looked at`;
      case "check": return `${one(c.pictures_ready || 0, "picture")} ready to look at`;
      case "learn": if (j.asks) return `${one(c.pictures_ready || 0, "picture")} ready to look at`;
        return `learned from ${one(c.examples_used || 0, "example")}`;
      case "piles": return j.asks ? `${one(c.pictures_ready || 0, "picture")} ready to look at` : `${one(c.piles_found || 0, "pile")} found`;
      case "dup_videos": return c.videos_compared === undefined ? `${one(c.videos_to_read || 0, "video")} to read` : `${one(c.dup_video_groups || 0, "group")} found`;
      case "tag_map": return `${items(c.assets_ok || 0)} counted`;
      case "undo": return undoParts(c);
      default: return changesOf(j) || "nothing to change";
    }
  }

  const KIND_ICON = { inventory: "search", score: "chip", tag: "spark", fix: "pencil", reorganize: "sliders", transfer: "swap", undo: "undo", check: "target", learn: "spark", piles: "search", dup_videos: "search", tag_map: "map", model_switch: "chip", model_delete: "trash" };
  const cap = (s) => s.replace(/^./, (x) => x.toUpperCase());

  // An earlier job as one line. A real run stands for its dry run too.
  function jobRow(j) {
    const from = j.mode === "live" && j.from_job;
    const state = j.state === "failed" ? (j.reason === "operator" ? pill("Stopped") : pill("Failed", "err"))
      : j.state === "paused" ? pill("Stopped")
        : j.mode === "live" ? pill("Written", "p")
          : j.dismissed ? pill("Dismissed") : looksOnly(j) || j.kind === "undo" ? null
            : j.written_as ? pill(`Real run is #${j.written_as.id}`)
              : j.replaced ? pill("Replaced") : pill("Dry run only");
    const at = new Date(j.updated_at);
    return h("a.jr", { href: `#/plan/${j.id}`, "data-k": `row-${j.id}` },
      h("span.ic", icon(KIND_ICON[j.kind] || "list")),
      h("span.t", h("b", j.auto ? autoName(j.kind) : jobTitle(j).replace(/ #\d+$/, "")),
        h("span", j.state === "done" ? `${cap(outcome(j))}.` : j.reason ? `${reasonOf(j)}.` : "Ended early.")),
      h("span.meta", state, h("span.n", from ? `#${from}, #${j.id}` : `#${j.id}`)),
      h("time.n", { datetime: j.updated_at }, at.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" })),
      icon("next"));
  }

  function dayWord(d) {
    const day = (x) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime();
    const gone = Math.round((day(new Date()) - day(d)) / 86400000);
    if (gone === 0) return "Today";
    if (gone === 1) return "Yesterday";
    return d.toLocaleDateString(undefined, { weekday: "long", day: "numeric", month: "long" });
  }

  function jobRows(list) {
    const written = new Set(list.filter((j) => j.mode === "live" && j.from_job).map((j) => j.from_job));
    const days = new Map();
    for (const j of list) {
      if (written.has(j.id)) continue; // shown with its real run
      const k = dayWord(new Date(j.updated_at));
      if (!days.has(k)) days.set(k, []);
      days.get(k).push(jobRow(j));
    }
    return [...days].map(([k, rows]) => h("section.day", { "data-k": `day-${k}` }, h("h3", k), h("div.jrs", ...rows)));
  }

  function jobCard(j, onChange) {
    const slot = h("div.slot");
    const c = j.counts || {};
    const acts = h("div.act");
    const run = (label, opts, fn) => {
      const b = btn(label, opts);
      b.addEventListener("click", () => act(b, slot, async () => { await fn(); await onChange(); }));
      return b;
    };
    const help = j.state === "paused" ? continueHelp(j) : null;
    if (j.state === "paused" && j.reason !== "operator") {
      const fix = fixButton(j);
      if (fix) acts.appendChild(fix);
      if (help) { const a = againButton(j, slot); if (a) acts.appendChild(a); }
      else if (!BY_ITSELF.includes(j.reason)) acts.appendChild(continueButton(j, run));
    }
    if (j.can_continue) acts.appendChild(carryOnButton(j, run));
    if (["pending", "running"].includes(j.state) || (j.state === "paused" && j.reason !== "operator")) {
      const s = stopButton(j, run);
      if (s) acts.appendChild(s);
    }
    if (readyToWrite(j)) add(acts, [linkBtn("Review", `#/plan/${j.id}`), dismissButton(j.id, run)]);
    else acts.appendChild(linkBtn(j.state === "done" ? "Details" : "Open", `#/plan/${j.id}`, "o"));
    if (canDelete(j)) acts.appendChild(deleteButton(j, slot, onChange));
    if (j.mode === "live" && ["done", "failed"].includes(j.state) && Object.keys(c).length && ["tag", "reorganize", "transfer", "ocr", "caption", "speech"].includes(j.kind)) {
      acts.appendChild(linkBtn("Undo…", "#/history", "g"));
    }
    const moment = j.state === "done" ? `finished ${when(j.updated_at)}`
      : j.state === "failed" ? `ended ${when(j.updated_at)}`
        : j.state === "paused" ? `paused ${when(j.updated_at)}`
          : `${j.state === "pending" ? "queued" : "started"} ${when(j.created_at)}`;
    const desc = [
      j.source ? `from ${j.source} to ${j.instance}` : j.instance,
      moment,
    ].join(", ") + (j.state === "paused" || (j.state === "failed" && j.reason) ? `. ${reasonOf(j)}.` : "");
    const keys = keysFor(j);
    const pills = [looksOnly(j) ? pill("Reads only") : modePill(j.mode), j.stopping ? pill("Stopping", "warn") : statePill(j.state, j.reason)];
    return h("section.card.job", { "data-k": `job-${j.id}`, "data-v": jobNow(j) },
      h("h3", jobTitle(j), ...pills),
      acts,
      h("p", desc),
      j.state === "pending" ? queueLine(j) : null,
      ["running", "paused"].includes(j.state) || j.can_continue ? progressBlock(j) : null,
      countRow(c, keys, modeOf(j)),
      j.state === "paused" ? h("p.note.warn", pauseHelp(j)) : null,
      pairLine(j),
      nextLine(j),
      slot);
  }

  // A second-opinion run that lets other jobs go first is queued, not waiting for you.
  function settle(j) {
    if (j.state === "paused" && j.reason === "judge_turn") { j.state = "pending"; j.turn = true; }
    return j;
  }

  async function jobs() {
    const r = await api("jobs");
    if (!S.olderPage) S.moreJobs = !!r.more;
    const have = new Set(r.jobs.map((j) => j.id));
    r.jobs.forEach(settle);
    S.jobs = [...r.jobs, ...S.older.filter((j) => !have.has(j.id))].sort((a, b) => b.id - a.id);
    markReplaced(S.jobs);
    S.jobsAt = Date.now();
    watchJobs(S.jobs);
    return S.jobs;
  }

  async function olderJobs() {
    const r = await api(`jobs?page=${S.olderPage + 1}`);
    S.olderPage += 1;
    S.moreJobs = !!r.more;
    const have = new Set(S.older.map((j) => j.id));
    S.older.push(...r.jobs.filter((j) => !have.has(j.id)));
  }

  // A dry run is out of date once a newer one of the same kind on the same
  // server is done. Transfers can be about different albums, so never those.
  function markReplaced(list) {
    const newest = new Map();
    const undone = new Map();
    // Real runs from before Siftar kept the link: the next one of the same kind.
    const loose = list.filter((j) => j.mode === "live" && !j.from_job && !j.auto && WRITABLE.has(j.kind));
    for (const j of list) {
      if (j.mode === "dry_run" && !j.written_as) {
        const w = loose.find((x) => x.id > j.id && x.kind === j.kind && x.instance === j.instance && x.source === j.source && x.move === j.move);
        if (w) j.written_as = { id: w.id, state: w.state, reason: w.reason };
      }
      if (j.kind === "undo" && j.mode === "live" && j.state !== "failed") undone.set(j.target, j.id);
      if (j.kind === "undo" && j.mode === "dry_run" && undone.has(j.target)) j.undone = undone.get(j.target);
      if (j.kind === "undo" && j.mode === "dry_run" && j.state === "done") {
        const key = `undo|${j.target}`;
        if (newest.has(key)) j.replaced = newest.get(key);
        else newest.set(key, j.id);
        continue;
      }
      if (j.mode !== "dry_run" || j.state !== "done" || !WRITABLE.has(j.kind) || j.kind === "transfer") continue;
      const key = `${j.kind}|${j.instance}`;
      if (newest.has(key)) j.replaced = newest.get(key);
      else newest.set(key, j.id);
    }
  }

  // ---------------------------------------------------- tag your library
  //
  // The four steps to tags, in order, with how far each one is and one button
  // for whatever comes next (see steps.py). Counts only.

  const LOOKED = (m) => m.seen + m.failed >= m.total;

  function lookLine(m) {
    const things = m.videos_only ? " videos" : "";
    const all = m.total && LOOKED(m);
    const line = h("div.look",
      h("b", m.name), h("span.n", all ? `All ${num(m.total)}${things}` : `${num(m.seen)} of ${num(m.total)}${things}`),
      m.total && !all ? bar(m.seen, m.total, `${m.name} has looked at`) : null);
    if (m.total && !m.seen && !m.failed) add(line, [h("span.note.warn", "Hasn't looked at anything yet.")]);
    if (m.safety_only) add(line, [h("span.note", "Not in your tag mapping, so it adds no tags, but it checks for child safety.")]);
    if (m.failed) add(line, [h("span.note", `${items(m.failed)} couldn't be read, so ${m.failed === 1 ? "it is" : "they are"} left out for now.`)]);
    return line;
  }

  function stepsCard(v, list) {
    const slot = h("div.slot");
    const run = v.run && list.find((j) => j.id === v.run.job);
    // More than one while several models look at once (Settings > Server load).
    const runs = (v.runs || []).map((r) => list.find((j) => j.id === r.job)).filter(Boolean);
    const several = runs.length > 1;
    const busy = (kind) => v.run && v.run.kind === kind;
    const p = v.preview;
    const w = p && p.written;
    const found = !!v.found.at;
    const looked = found && v.models.every(LOOKED) && v.blocked === null;
    const previewed = looked && !!p && p.current && !p.dismissed;
    const nothing = previewed && !p.tags_added && !p.tags_removed;
    const wrote = previewed && !!w && w.state === "done" && !w.undone;
    const ok = [found, looked, previewed, wrote || nothing];
    const on = v.run || (v.stopped || [])[0];
    const at = on ? { inventory: 0, score: 1, tag: 2 }[on.kind] : v.next === "writing" ? 3 : ok.indexOf(false);

    const go = (label, kind) => {
      const b = btn(label, { kind, disabled: S.status.paused, title: S.status.paused ? "Resume Siftar first (Pause everything is on)." : undefined });
      b.addEventListener("click", () => act(b, slot, async () => { await api("steps", { instance: v.instance }); await refresh(); }));
      return b;
    };
    const acts = [];
    const unseen = v.models.reduce((n, m) => Math.max(n, m.total - m.seen - m.failed), 0);
    const total = v.found.items;
    let title;
    let say;
    switch (v.next) {
      case "blocked":
        title = "Tag your library";
        say = ERRORS[v.blocked];
        if (v.blocked === "no_models") acts.push(linkBtn("Open Models", "#/models"));
        break;
      case "running":
        title = at === 0 ? "Finding your photos" : at === 1 ? (several ? `${one(runs.filter((j) => j.state !== "paused").length, "model")} looking at your photos` : `${v.run.model || "A model"} is looking at your photos`) : "Working out the tags";
        say = "It stops at the preview, so you can check the tags before anything is written.";
        if (several) {
          const stop = btn("Stop…", { kind: "g", icon: "stop" });
          stop.addEventListener("click", () => act(stop, slot, async () => {
            const yes = await confirmDialog({
              title: `Stop all ${num(runs.length)} models?`,
              body: ["Each stops after the item it is on. Nothing has been written: these jobs only look. You can continue them later, also after an update."],
              ok: "Stop them",
            });
            if (!yes) return;
            // One that ended meanwhile needs no stop.
            for (const j of runs) await api(`jobs/${j.id}/stop`, {}).catch((e) => { if (e.code !== "not_stoppable") throw e; });
            await refresh();
          }));
          if (!runs.every((j) => j.stopping)) acts.push(stop);
          acts.push(linkBtn("Open jobs", "#/jobs", "o"));
        } else if (run) {
          acts.push(stopButton(run, (label, opts, fn) => {
            const b = btn(label, opts);
            b.addEventListener("click", () => act(b, slot, async () => { await fn(); await refresh(); }));
            return b;
          }), linkBtn("Open", `#/plan/${run.id}`, "o"));
        }
        break;
      case "paused":
        title = "Tagging is paused";
        say = run ? `${reasonOf(run)}. ${pauseHelp(run)} The steps after it wait.` : "Open the job to see why. The steps after it wait.";
        acts.push(go("Start again", "g"), linkBtn("Open", `#/plan/${v.run.job}`));
        break;
      case "stopped": {
        const held = v.stopped;
        title = "You stopped this part way";
        say = "Continue goes on from where it was. What is done already isn't done again.";
        const more = btn("Continue", { icon: "play", disabled: S.status.paused, title: S.status.paused ? "Resume Siftar first (Pause everything is on)." : undefined });
        more.addEventListener("click", () => act(more, slot, async () => {
          // One that went on or ended meanwhile is fine.
          for (const x of held) await api(`jobs/${x.job}/continue`, {}).catch((e) => { if (e.code !== "not_paused") throw e; });
          await refresh();
        }));
        acts.push(more, go("Start again", "g"));
        break;
      }
      case "review":
        title = p.tags_added ? `${one(p.tags_added, "tag")} ready for you to check` : `${one(p.tags_removed, "tag")} to remove, for you to check`;
        say = `Worked out ${when(p.at)}, from ${items(p.checked)}. Nothing goes to Immich until you press Write for real.`;
        acts.push(dismissButton(p.job, (label, opts, fn) => {
          const b = btn(label, opts);
          b.addEventListener("click", () => act(b, slot, async () => { await fn(); await refresh(); }));
          return b;
        }), linkBtn("Review", `#/plan/${p.job}`));
        break;
      case "writing":
        title = w.state === "paused" ? "Writing the tags is paused" : "Writing the tags to Immich";
        say = w.state === "paused" ? "Open it to see why and continue." : "You can leave this page. Undo it any time from History.";
        acts.push(linkBtn("Open", `#/plan/${w.job}`, w.state === "paused" ? undefined : "o"));
        break;
      case "done":
        title = nothing && !wrote ? "Everything is up to date" : "Your library has its tags";
        say = nothing && !wrote ? "Every step is done, and there is nothing to change in Immich." : "Every step is done. You can undo the last run from History.";
        acts.push(go("Check for new photos", "o"));
        break;
      default:
        title = !found ? "Tag your library" : unseen ? `${items(unseen)} to look at` : "Time for a new preview";
        say = `${p && p.dismissed && looked ? (w ? "You dismissed the last preview. " : "You dismissed the last preview, and nothing from it was written. ") : ""}One button does what is missing, and stops at a preview for you to check. Nothing is written to Immich until you say so.`;
        acts.push(go("Look and preview"));
    }

    const halted = ["paused", "stopped"].includes(v.next) || (v.next === "writing" && w.state === "paused");
    const seen = v.models.filter(LOOKED).length;
    const under = [
      found ? items(total) : "Not yet",
      at === 1 && !several && run && run.progress && run.progress.total ? `${Math.floor((run.progress.done / run.progress.total) * 100)}%` : v.models.length ? `${num(seen)} of ${one(v.models.length, "model")} done` : "No model yet",
      at === 2 && busy("tag") ? "Working" : previewed ? `${num((p.tags_added || 0) + (p.tags_removed || 0))} changes` : p ? (p.dismissed ? "Dismissed" : "Out of date") : "Not yet",
      wrote ? "Written" : nothing ? "Nothing to write" : v.next === "writing" ? "Writing" : previewed && w && w.undone ? "Undone" : "After your OK",
    ];
    const names = ["Find photos", "Models look", "Preview", "Write to Immich"];
    const track = h("ol.way", { "aria-label": "The steps to tags" }, ...names.map((t, i) => {
      const past = ok[i] && at !== i;
      const cls = past ? "li.leg.past" : at === i ? (halted ? "li.leg.here.halt" : v.run || v.next === "writing" ? "li.leg.here.work" : "li.leg.here") : "li.leg";
      return h(cls, at === i ? { "aria-current": "step" } : {},
        h("span.nr", past ? icon("check") : String(i + 1)),
        h("b", t), h("span.note.n", under[i]));
    }));
    const job = run || (v.next === "writing" && list.find((j) => j.id === w.job));
    const how = (j) => (["running", "paused"].includes(j.state) ? progressBlock(j) : queueLine(j));
    const moving = several
      ? h("div.looks", ...runs.map((j) => h("div", h("a", { href: `#/plan/${j.id}` }, j.model || jobTitle(j)), how(j))))
      : job ? how(job) : null;
    const looks = v.models.length ? h("details.fold", { "data-fold": "looks" },
      h("summary", `What each model has looked at (${num(seen)} of ${num(v.models.length)} done)`),
      h("div.looks", ...v.models.map((m) => lookLine(m)),
        v.not_mapped.length ? h("p.note.warn", `Switched on, but your tag mapping file has no lines for ${v.not_mapped.length === 1 ? "it" : "them"}: ${v.not_mapped.join(", ")}. ${v.not_mapped.length === 1 ? "It adds" : "They add"} no tags.`) : null)) : null;
    return h("section.card.hero", { "data-k": "steps", "data-v": `${v.instance} ${v.next} ${p ? p.job : ""} ${(v.stopped || []).map((x) => x.job).join(" ")} ${(several ? runs : run ? [run] : []).map((j) => `${j.id} ${jobNow(j)}${j.stopping ? " stopping" : ""}`).join(" ")}` },
      h("div.head", h("div.lead", h("h2", title), h("p", say)), h("div.end", ...acts)),
      slot, track, moving, looks);
  }

  // Why a finished preview of the tags found nothing.
  function zeroLine(j, v, checked) {
    if (j.kind !== "tag" || j.mode !== "dry_run" || j.state !== "done") return null;
    const c = j.counts || {};
    if (checked) {
      return c.tags_added || c.tags_removed ? null
        : h("p.note", "Nothing to change. Either these items already have their tags, or what the models saw isn't in your tag mapping file or scored below its cutoff.");
    }
    const why = v && v.blocked ? ERRORS[v.blocked]
      : "It found 0 items because no model had looked at your photos yet. A preview only uses what the models already saw.";
    return h("p.note.warn", `${why} `, h("a", { href: "#/overview" }, "Tag your library on Overview"), " shows the steps in order.");
  }

  // ------------------------------------------------------------- overview

  // The latest changes. While a job runs the page asks every two seconds,
  // which is too often to add up the whole history.
  const HISTORY_MS = 20000;
  let recentHist = { at: 0, for: "", value: null };
  async function latest() {
    const t = S.status?.totals || {};
    const now = [S.status?.jobs?.running, S.status?.jobs?.pending, t.undoable_jobs, t.tags_owned, t.items_with_siftar_tags].join(" ");
    if (!recentHist.value || recentHist.for !== now || Date.now() - recentHist.at > HISTORY_MS) {
      const value = await api("history").catch(() => null);
      // One that failed isn't kept, so the next refresh asks again.
      if (!value) return recentHist.value || { batches: [] };
      recentHist = { at: Date.now(), for: now, value };
    }
    return recentHist.value;
  }

  SCREENS.overview = async () => {
    const st = S.status;
    const inst = instanceId();
    const [list, hist, models, flow] = await Promise.all([
      jobs(),
      latest(),
      api("models").catch(() => ({ models: [] })),
      inst ? api(`steps?instance=${encodeURIComponent(inst)}`) : null,
    ]);
    const running = list.filter((j) => j.state === "running");
    const queued = list.filter((j) => j.state === "pending").sort((a, b) => a.id - b.id);
    // The steps card has its own Review button, so its preview isn't listed twice.
    // Neither is one that is out of date: the steps make a new one.
    const shown = flow && flow.preview && (flow.next === "review" || !flow.preview.current) ? flow.preview.job : null;
    const ready = list.filter((j) => readyToWrite(j) && j.id !== shown);
    const waits = (st.waiting || []).filter((w) => !w.items);
    const parked = (st.waiting || []).find((w) => w.items);
    const waitN = ready.length + waits.reduce((n, w) => n + (w.jobs || 0) + (w.requests || 0) + (w.servers ? 1 : 0), 0);
    const out = [head("Overview")];

    if (!st.instances.length) {
      out.push(card("No Immich server set up yet",
        h("p.say", "Add the Immich server Siftar should work on. You'll need its address and an API key."),
        h("div.head", linkBtn("Add Immich server", "#/settings/servers"))));
      return out;
    }

    const W = st.worker || {};
    if (W.state === "stopped" || (W.state === "unknown" && queued.length)) {
      const [, label, text] = workerState(W);
      out.push(h("section.card.line", checkLine("warn", label,
        `${text} The worker is the Siftar service that runs jobs. Check on the server that it is started.`)));
    }
    if (flow) out.push(stepsCard(flow, list));
    // The steps card shows its own job.
    const writing = flow && flow.next === "writing" ? flow.preview.written.job : null;
    const others = [...running, ...queued.slice(0, 3)].filter((j) => j.id !== writing && !(flow && (flow.runs || []).some((r) => r.job === j.id)));
    for (const r of others) out.push(jobCard(r, () => refresh()));
    if (queued.length > 3) out.push(h("p.note", h("a", { href: "#/jobs" }, `${num(queued.length - 3)} more in the queue`)));

    const waitCard = h("section.card", { "data-k": "wait" }, h("h2", "Waiting for you"));
    for (const j of ready.slice(0, 5)) {
      add(waitCard, [h("div.wait", h("span.dot"),
        h("div.t", h("b", "Dry run ready to review"), h("span", `${jobTitle(j)} on ${j.instance}, finished ${when(j.updated_at)}`)),
        linkBtn("Review", `#/plan/${j.id}`))]);
    }
    for (const w of waits) {
      const detail = w.requests ? `${num(w.requests)} to answer` : w.servers ? `On ${w.instance}` : `${num(w.jobs)} ${w.jobs === 1 ? "job" : "jobs"}`;
      add(waitCard, [h("div.wait", h("span.dot.warn"),
        h("div.t", h("b", reasonName(w.reason)), h("span", detail)),
        w.servers ? null : linkBtn("Open", w.requests ? "#/settings/ai" : "#/jobs", "g"))]);
    }
    // Nothing to press for these, so they don't count as waiting.
    if (parked) add(waitCard, [h("p.note", `${items(parked.items)} set aside: Siftar couldn't read ${parked.items === 1 ? "it" : "them"} after several tries, so jobs leave ${parked.items === 1 ? "it" : "them"} out. `, h("a", { href: "#/photos/failed" }, "See what couldn't be read"))]);

    if (waitN || parked) out.push(waitCard);

    // What Siftar changed lately, with the way back beside it.
    const recent = h("section.card", h("div.head", h("h2", "Latest changes"), h("div.end", h("a.more-link", { href: "#/history" }, "All changes"))));
    const lately = (hist.batches || []).filter((b) => b.kind !== "learn").slice(0, 4);
    if (!lately.length) add(recent, [h("p.note", "Nothing written yet. When Siftar changes something in Immich, it shows here, and you can undo it.")]);
    for (const b of lately) {
      const what = Object.entries(b.changes).filter(([a]) => !a.endsWith(".create")).map(([a, n]) => actionWords(a, n)).join(", ");
      add(recent, [h("div.chg", { "data-k": `chg-${b.auto ? `${b.kind}-${b.of}-${b.instance}-${b.day}` : b.job}` },
        h("span.ic", icon(KIND_ICON[b.kind] || "list")),
        h("div.t", h("b", b.auto ? `${b.kind === "undo" ? "Undo: " : ""}${autoName(b.of)}` : kindName(b.kind)), h("span", `${what || "No changes"} on ${b.instance}`)),
        h("span.when", when(b.at)),
        isUndone(b) ? pill("Undone") : b.kind === "undo" ? null : h("a.btn.g.sm", { href: "#/history", "aria-label": `Undo ${b.auto ? autoName(b.of) : kindName(b.kind)}…` }, icon("undo"), h("span", "Undo…")))]);
    }

    const t = st.totals || {};
    const total = flow ? flow.found.items : 0;
    const tagged = Math.min(total, t.items_with_siftar_tags || 0);
    const lib = h("section.card.lib", h("h2", "In your library"),
      total ? h("div.cov", h("b.big", { "data-n": tagged }, num(tagged)), h("span", `of ${items(total)} have Siftar's tags`)) : null,
      total ? bar(tagged, total, "Items with Siftar's tags") : null,
      h("div.trio",
        h("span", nb(t.tags_owned), t.tags_owned === 1 ? "tag" : "tags"),
        h("span", nb(t.albums_owned), t.albums_owned === 1 ? "album" : "albums"),
        h("span", nb(t.undoable_jobs), t.undoable_jobs === 1 ? "run you can undo" : "runs you can undo")));

    const here = st.instances.find((i) => i.id === inst);
    out.push(h("div.g-main", recent, h("div.rows", lib, here && here.autotag ? autotagCard(here) : null,
      here && here.autorules && (here.autotag.on || here.autorules.on) ? autorulesCard(here) : null)));

    // One line while all is well; it opens by itself when something isn't.
    const backend = (models.models || []).map((m) => m.backend).find(Boolean);
    const [wKind, wLabel, wText] = workerState(W);
    const down = st.instances.filter((i) => i.health === "failing");
    const up = st.instances.filter((i) => i.health === "ok").length;
    const all = up === st.instances.length;
    const servers = all ? `${one(up, "server")} reachable` : up ? `${num(up)} of ${num(st.instances.length)} servers reachable, the rest not checked lately` : "servers not checked lately";
    const halted = st.paused_jobs?.length || 0;
    const trouble = down.length || wKind === "warn" || st.paused || halted;
    out.push(h("details.card.line.health", { "data-fold": trouble ? "health-bad" : "health", open: Boolean(trouble) },
      h("summary", icon(trouble ? "alert" : "shield"),
        h("b", trouble ? (down.length ? `Can't reach ${down.map((i) => i.id).join(" and ")}` : st.paused ? "Siftar is paused" : wKind === "warn" ? wLabel : `${one(halted, "job")} paused, waiting for you`) : all ? "Everything is running fine" : "Nothing needs your attention"),
        h("span", trouble ? "" : `Safety checks on, ${servers}`)),
      ...st.instances.map((i) => h("div.check", healthDot(i), h("div", h("b", i.id), h("div.note", healthOf(i)[1])))),
      checkLine(wKind === "warn" || wKind === "muted" ? "warn" : "ok", wLabel, wText),
      checkLine("ok", "Runs on", backend ? backendName(backend) : "Not measured yet. Run the speed test (siftar bench) on the server."),
      checkLine(st.paused ? "warn" : "ok", "Safety checks", st.paused ? "On. Siftar is paused." : "On")));
    return out;
  };

  // ------------------------------------------------------ tag new uploads
  // One server's switch and its counts. The same card sits on Overview and,
  // smaller, in Settings. Switching on needs a finished dry run of the
  // current models and mapping; the confirm repeats its counts.

  const AT_STATE = {
    off: ["Off", null],
    watching: ["Watching", "ok"],
    working: ["Tagging", "p"],
    waiting_for_you: ["Waiting for you", "warn"],
    paused: ["Paused", "warn"],
    daily_cap: ["Daily limit reached", "warn"],
  };

  const AT_REFUSED = {
    mapping_missing: "Siftar can't read your tag mapping file yet.",
    no_models: "No model used by your tag mapping is switched on yet. Switch one on in Models.",
    tags_unanswered: "The last dry run of Tag photos found a tag that would go on nearly everything. Open it in Jobs and say whether that is right.",
    dry_run_required: "First run a dry run of Tag photos on this server, so you can see what the current models and mapping would do.",
    needs_backfill: "First tag the whole library once (a dry run, then Write for real), so Siftar knows where to start watching.",
  };

  const AT_WAITING = {
    models_changed: "The models or the tag mapping changed since you switched this on. New items are still counted, but nothing is tagged until you run a new dry run and approve it.",
    batch_paused: "A batch was stopped by a safety check. Look at it in Jobs: continue it or stop it.",
    batch_failed: "A batch hit a problem and stopped. Try again puts its items back in the queue.",
    identity_changed: "The Immich server's version or key owner isn't what Siftar checked when it was set up, so Siftar stopped asking it for new items. After an Immich update, press Test in Settings > Immich servers, then Accept. If you changed the account on purpose, press Edit, Test connection and Save there. Checks then start again on their own.",
  };

  async function autotagOn(inst, at, again) {
    const dry = at.dry_run ? await api(`jobs/${at.dry_run}`).catch(() => null) : null;
    const c = (dry && dry.counts) || {};
    const yes = await confirmDialog({
      title: again ? `Start tagging new uploads on ${inst} again?` : `Tag new uploads on ${inst}?`,
      body: [
        `Siftar checks ${inst} for new photos and videos every ${num(at.poll_minutes)} minutes and tags them for real, ${num(at.batch_size)} at a time, up to ${num(at.daily_cap)} a day.`,
        dry ? `It uses the models and mapping of dry run #${dry.id} (${when(dry.updated_at)}): ${num(c.assets_changed || 0)} items would change, ${num(c.tags_added || 0)} tags added, ${num(c.tags_removed || 0)} removed.` : null,
        "Every safety check stays on, and each batch can be undone from History.",
      ].filter(Boolean),
      ok: again ? "Approve and go on" : "Switch on",
    });
    if (!yes) return false;
    await api(`autotag/${inst}`, { on: true });
    return true;
  }

  function autotagLines(at) {
    const lines = [];
    if (at.last_check) lines.push(`Last check ${when(at.last_check)}.`);
    else if (at.on) lines.push("Not checked yet. The first check runs within a minute.");
    if (at.error && at.on) lines.push("The last check couldn't reach Immich. Siftar tries again on its own.");
    return lines.join(" ");
  }

  function autotagCard(i, compact) {
    const at = i.autotag;
    const slot = h("div.slot");
    const [label, kind] = AT_STATE[at.state] || [words(at.state), null];
    const toggle = switchBox(`at-${i.id}`, at.on, compact ? "Tag new uploads" : h("b", "Tag new uploads"), (want) => act(toggle.querySelector("input"), slot, async () => {
      try {
        if (want) {
          if (!(await autotagOn(i.id, at, false))) { render(false); return; }
        } else {
          await api(`autotag/${i.id}`, { on: false });
        }
      } finally {
        await refresh();
      }
    }), !at.on && !at.can_switch_on);
    const parts = [h("div.head", toggle, pill(label, kind))];
    if (compact) return h("div", ...parts, slot);

    parts.push(h("p.say", at.on
      ? `Checks every ${num(at.poll_minutes)} minutes. ${autotagLines(at)}`
      : "Off. When it's on, Siftar checks for new photos and videos every few minutes and tags them for real, with every safety check on."));
    if (at.on || at.found_total) {
      parts.push(h("div.counts.n",
        h("span", "Tagged today", nb(at.items_today)),
        h("span", "Waiting", nb(at.waiting + at.in_batch)),
        h("span", "Found so far", nb(at.found_total))));
    }
    if (at.waiting_over_limit) {
      const t = at.limit_frees_at ? new Date(at.limit_frees_at) : null;
      const at_ = t && !Number.isNaN(t.getTime()) ? t.toLocaleString(undefined, { weekday: "short", hour: "numeric", minute: "2-digit" }) : null;
      parts.push(checkLine("warn", `${num(at.waiting_over_limit)} waiting (daily limit)`,
        `Up to ${num(at.daily_cap)} items are tagged in any 24 hours.${at_ ? ` The next batch can start ${at_}.` : ""}`));
    }
    if (at.on && at.waiting_reason) {
      const acts = h("div.act");
      if (at.waiting_reason === "models_changed") {
        if (!at.can_switch_on) {
          const b = btn("Start dry run", { icon: "flask" });
          b.addEventListener("click", () => act(b, slot, async () => {
            const r = await api("jobs", { kind: "tag", instance: i.id });
            location.hash = `#/plan/${r.job}`;
          }));
          acts.appendChild(b);
        } else {
          const b = btn("Approve…", { icon: "check" });
          b.addEventListener("click", () => act(b, slot, async () => {
            if (await autotagOn(i.id, at, true)) await refresh();
          }));
          acts.appendChild(b);
        }
      } else if (at.waiting_reason === "batch_failed") {
        const b = btn("Try again", { icon: "play" });
        b.addEventListener("click", () => act(b, slot, async () => {
          await api(`autotag/${i.id}`, { on: true });
          await refresh();
        }));
        acts.appendChild(b);
      } else if (at.batch) {
        acts.appendChild(linkBtn("Open batch", "#/jobs", "o"));
      }
      parts.push(h("div.wait", h("span.dot.warn"),
        h("div.t", h("b", "Waiting for you"), h("span", AT_WAITING[at.waiting_reason] || words(at.waiting_reason))), acts));
    }
    if (!at.on && !at.can_switch_on && at.refused) {
      parts.push(checkLine("warn", "Not ready to switch on", AT_REFUSED[at.refused] || words(at.refused)));
    }
    // What the switch and the buttons act on, and what their questions quote.
    const now = [at.on, at.state, at.waiting_reason, at.can_switch_on, at.dry_run, at.poll_minutes, at.batch_size, at.daily_cap];
    return h("section.card.at", { "data-k": `uploads-${i.id}`, "data-v": now.join(" ") }, ...parts, slot);
  }

  // ------------------------------------------------ sort new uploads
  // Rules that run by themselves on what Tag new uploads has just tagged.

  const AR_REFUSED = {
    tagging_off: "Switch on Tag new uploads first (on Overview). Your rules sort what it tags.",
    rules_missing: "Siftar can't read your rules file yet. Add a rule and save it on the Rules page.",
    no_rules: "None of your rules can run on new uploads by themselves. That takes a rule that is on and sets an album, archive, favourite or rating.",
    dry_run_required: "First do a dry run of your rules as they are now.",
    needs_real_run: "Review your dry run and write it for real first.",
  };

  const AR_WAITING = {
    rules_changed: "Your rules or tags changed, or you undid their real run. New items wait until you approve again.",
    batch_paused: "A batch was stopped by a safety check. Look at it in Jobs: continue it or stop it.",
    batch_failed: "A batch hit a problem and stopped. Try again puts its items back in the queue.",
  };

  // What stays with the rules you start yourself, in words.
  function onlyByHand(r) {
    const parts = [];
    if (r.trash) parts.push(one(r.trash, "trash rule"));
    if (r.stack) parts.push(`the stacking in ${one(r.stack, "rule")}`);
    if (r.albums) parts.push(one(r.albums, "album clean-up"));
    if (r.duplicates) parts.push("duplicates");
    return parts.length ? `Left for the runs you start yourself: ${parts.join(", ")}.` : null;
  }

  async function autorulesOn(inst, ar, again) {
    const yes = await confirmDialog({
      title: again ? `Start sorting new uploads on ${inst} again?` : `Sort new uploads on ${inst}?`,
      body: [
        `After each batch of Tag new uploads, ${one(ar.runs.rules, "rule")} of yours ${ar.runs.rules === 1 ? "sorts" : "sort"} just those items for real: albums, archive, favourite and rating, as in dry run #${ar.dry_run}.`,
        onlyByHand(ar.runs),
        "It only looks at new items and never takes anything back. Every safety check stays on, and you can undo a day from History.",
      ].filter(Boolean),
      ok: again ? "Approve and go on" : "Switch on",
    });
    if (!yes) return false;
    await api(`autorules/${inst}`, { on: true });
    return true;
  }

  function autorulesCard(i) {
    const ar = i.autorules;
    const slot = h("div.slot");
    const [label, kind] = { working: ["Sorting", "p"], tagging_off: ["Waiting for Tag new uploads", "warn"] }[ar.state] || AT_STATE[ar.state] || [words(ar.state), null];
    const toggle = switchBox(`ar-${i.id}`, ar.on, h("b", "Sort new uploads with your rules"), (want) => act(toggle.querySelector("input"), slot, async () => {
      try {
        if (want) {
          if (!(await autorulesOn(i.id, ar, false))) { render(false); return; }
        } else {
          await api(`autorules/${i.id}`, { on: false });
        }
      } finally {
        await refresh();
      }
    }), !ar.on && !ar.can_switch_on);
    const parts = [h("div.head", toggle, pill(label, kind))];
    const hand = onlyByHand(ar.runs);
    parts.push(h("p.say", `${ar.on
      ? `${one(ar.runs.rules, "rule")} ${ar.runs.rules === 1 ? "runs" : "run"} on each batch of new items once it is tagged.`
      : "Off. When it's on, your rules sort new photos and videos as soon as they are tagged: albums, archive, favourite and rating."}${hand ? ` ${hand}` : ""}`));
    if (ar.on || ar.waiting) {
      parts.push(h("div.counts.n",
        h("span", "Looked at today", nb(ar.items_today)),
        h("span", "Waiting", nb(ar.waiting))));
    }
    const dryRun = () => {
      const b = btn("Start dry run", { icon: "flask" });
      b.addEventListener("click", () => act(b, slot, async () => {
        const r = await api("jobs", { kind: "rules", instance: i.id });
        location.hash = `#/plan/${r.job}`;
      }));
      return b;
    };
    // The button for what is missing, if it's something to press.
    const next = () => (ar.refused === "dry_run_required" ? dryRun()
      : ar.refused === "needs_real_run" ? linkBtn("Review", `#/plan/${ar.dry_run}`)
        : ["rules_missing", "no_rules"].includes(ar.refused) && page() !== "rules" ? linkBtn("Open Rules", "#/rules") : null);
    if (ar.on && ar.later) {
      parts.push(h("p.note", `${items(ar.later)} will be looked at again later, when Immich may know who is on them.`));
    }
    if (ar.state === "daily_cap") {
      parts.push(checkLine("warn", `${num(ar.waiting)} waiting (daily limit)`, "The rest are sorted when the limit has room again."));
    }
    if (ar.on && ar.waiting_reason) {
      const acts = h("div.act");
      let why = AR_WAITING[ar.waiting_reason] || words(ar.waiting_reason);
      if (ar.waiting_reason === "rules_changed") {
        if (ar.can_switch_on) {
          const b = btn("Approve…", { icon: "check" });
          b.addEventListener("click", () => act(b, slot, async () => {
            if (await autorulesOn(i.id, ar, true)) await refresh();
          }));
          acts.appendChild(b);
        } else {
          why = `${why} ${AR_REFUSED[ar.refused] || ""}`;
          add(acts, [next()]);
        }
      } else if (ar.waiting_reason === "batch_failed" && ar.can_switch_on) {
        const b = btn("Try again", { icon: "play" });
        b.addEventListener("click", () => act(b, slot, async () => {
          await api(`autorules/${i.id}`, { on: true });
          await refresh();
        }));
        acts.appendChild(b);
      } else if (ar.waiting_reason === "batch_failed") {
        why = `${why} ${AR_REFUSED[ar.refused] || ""}`;
        add(acts, [next()]);
      } else if (ar.batch) {
        why = ar.batch_reason ? `${reasonOf({ reason: ar.batch_reason, rules: ar.batch_rules })}. ${why}` : why;
        acts.appendChild(linkBtn("Open batch", "#/jobs", "o"));
      }
      parts.push(h("div.wait", h("span.dot.warn"), h("div.t", h("b", "Waiting for you"), h("span", why)), acts));
    }
    if (!ar.on && !ar.can_switch_on && ar.refused) {
      parts.push(h("div.wait", h("span.dot.warn"), h("div.t", h("b", "Not ready to switch on"), h("span", AR_REFUSED[ar.refused] || words(ar.refused))), h("div.act", next())));
    }
    const now = [ar.on, ar.state, ar.waiting_reason, ar.can_switch_on, ar.refused, ar.dry_run, ...Object.values(ar.runs)];
    return h("section.card.at", { "data-k": `sorting-${i.id}`, "data-v": now.join(" ") }, ...parts, slot);
  }

  function backendName(b) {
    return { cpu: "Processor (CPU)", vulkan: "Graphics chip (Vulkan)", rocm: "Graphics chip (ROCm)" }[b] || words(b);
  }

  // ----------------------------------------------------------------- jobs

  function newJobDialog() {
    const st = S.status;
    return new Promise((resolve) => {
      const kind = h("select.in", { id: "nj-kind" },
        h("option", { value: "steps" }, "Tag photos: find, look and preview"),
        h("option", { value: "rules" }, "Apply rules"),
        h("option", { value: "inventory" }, "Only find photos"),
        h("option", { value: "score" }, "Only look at photos, with one model"),
        h("option", { value: "tag" }, "Only preview the tags"),
        h("option", { value: "route" }, "Sort by style"));
      const inst = h("select.in", { id: "nj-inst" },
        ...st.instances.map((i) => h("option", { value: i.id, selected: i.id === instanceId() }, i.id)));
      const model = h("select.in", { id: "nj-model" });
      const modelRow = h("label.f", { for: "nj-model", hidden: true }, "Model", model);
      kind.addEventListener("change", async () => {
        modelRow.hidden = kind.value !== "score";
        if (!modelRow.hidden && !model.options.length) {
          try {
            const ms = (await api("models")).models.filter((m) => m.status === "active");
            model.replaceChildren(...[...new Set(ms.map((m) => m.name))].map((n) => h("option", { value: n }, n)));
          } catch { /* the error shows when the job is made */ }
        }
      });
      const slot = h("div.slot");
      const d = h("dialog", { "aria-labelledby": "nj-t" });
      const close = (v) => { d.close(); d.remove(); resolve(v); };
      const go = btn("Start dry run", { icon: "flask" });
      go.addEventListener("click", () => act(go, slot, async () => {
        const body = { kind: kind.value, instance: inst.value };
        if (kind.value === "score") body.model = model.value || undefined;
        const r = kind.value === "steps" ? await api("steps", { instance: inst.value }) : await api("jobs", body);
        close(r.job);
      }));
      add(d, [
        h("h2", { id: "nj-t" }, "New dry run"),
        h("p.note", "Every job starts as a dry run. Nothing is written until you review the result and choose Write for real."),
        h("label.f", { for: "nj-kind" }, "What to do", kind),
        h("label.f", { for: "nj-inst" }, "Immich server", inst),
        modelRow,
        slot,
        h("div.end", btn("Cancel", { kind: "g", onclick: () => close(null) }), go),
      ]);
      d.addEventListener("cancel", (e) => { e.preventDefault(); close(null); });
      document.body.appendChild(d);
      d.showModal();
    });
  }

  async function openNewJob() {
    const id = await newJobDialog();
    if (id) location.hash = `#/plan/${id}`;
  }

  function jobList(list, empty) {
    const shown = list.filter((j) => matches(jobTitle(j), j.instance, j.state, j.kind));
    if (!shown.length) return [card(null, h("p.say", S.q ? "Nothing matches your search." : empty))];
    return shown.map((j) => jobCard(j, () => refresh()));
  }

  // How a change is made, in three steps, at the top of Jobs.
  function stepsStrip(known) {
    const step = (n, title, text) => h("li", h("b", h("span.nr", String(n)), title), h("span", text));
    const strip = h("ol.steps", { "aria-label": "How jobs work" },
      step(1, "Dry run", "Siftar works out what it would change. Nothing is written."),
      step(2, "Review", "Open it to see the counts and safety checks."),
      step(3, "Write for real", "A real run makes the changes, in steps. Undo it any time from History."));
    // Once you have written something for real, it folds away.
    return known ? h("details.fold", { "data-fold": "how-jobs" }, h("summary", "How jobs work"), strip) : strip;
  }

  // One Jobs page: what runs now, what waits for you, then everything else.
  SCREENS.jobs = async () => {
    const list = await jobs();
    const now = list.filter((j) => j.state === "running" || j.state === "pending").sort((a, b) => (a.state === b.state ? a.id - b.id : a.state === "running" ? -1 : 1));
    const ready = list.filter(readyToWrite);
    const paused = list.filter((j) => j.state === "paused" && j.reason !== "operator");
    const halted = list.filter((j) => j.can_continue);
    const yours = [...paused, ...ready];
    const ids = new Set([...now, ...yours, ...halted].map((j) => j.id));
    const rest = list.filter((j) => !ids.has(j.id));
    const out = [
      steadyHead("Jobs", btn("New dry run", { icon: "plus", onclick: openNewJob, disabled: !S.status.instances.length })),
      stepsStrip(list.some((j) => j.mode === "live" && j.state === "done")),
    ];
    if (!list.length) {
      out.push(card(null, h("p.say", "No jobs yet. Start one with New dry run.")));
      return out;
    }
    const section = (title, items) => {
      const shown = items.filter((j) => matches(jobTitle(j), j.instance, j.state, j.kind));
      if (!shown.length) return;
      out.push(h("h2.sub", title, h("span.pill", String(shown.length))));
      out.push(...shown.map((j) => jobCard(j, () => refresh())));
    };
    section(now.some((j) => j.state === "running") ? "Running now" : "In the queue", now);
    section("Waiting for you", yours);
    section("Stopped by you", halted);
    const past = rest.filter((j) => matches(jobTitle(j), j.instance, j.state, j.kind));
    if (past.length) out.push(h("h2.sub", "Earlier"), ...jobRows(past));
    if (S.q && out.length === 2) out.push(card(null, h("p.say", "Nothing matches your search.")));
    if (S.moreJobs) {
      const slot = h("div.slot");
      const more = btn("Show older jobs", { kind: "g" });
      more.addEventListener("click", () => act(more, slot, async () => { await olderJobs(); await render(false); }));
      out.push(h("div.more", more), slot);
    }
    return out;
  };

  // The old Dry runs page is part of Jobs now; keep its address working.
  SCREENS["dry-runs"] = async () => {
    history.replaceState(null, "", "#/jobs");
    paintShell();
    return SCREENS.jobs();
  };

  // ------------------------------------------------------------ plan

  SCREENS.plan = async (id) => {
    const jid = Number(id);
    if (!Number.isInteger(jid) || jid < 1) throw new ApiError("not_found", 404);
    const p = await api(`jobs/${jid}/plan`);
    const j = settle(p.job);
    const c = j.counts || {};
    const isUndo = j.kind === "undo";
    const kindTitle = isUndo ? `Undo dry run #${j.id}` : looksOnly(j) ? jobTitle(j) : j.mode === "dry_run" ? `Dry run: ${jobTitle(j)}` : `Real run: ${jobTitle(j)}`;
    const title = isUndo && j.mode === "live" ? jobTitle(j) : kindTitle;
    const slot = h("div.slot");
    const actions = [];
    let why = null;
    const run = (label, opts, fn) => {
      const b = btn(label, opts);
      b.addEventListener("click", () => act(b, slot, async () => { await fn(); await refresh(); }));
      return b;
    };

    if (j.state === "pending" || j.state === "running") {
      const s = stopButton(j, run);
      const what = looksOnly(j) ? "It only reads, and writes nothing to Immich."
        : j.mode === "dry_run" ? `It's a dry run: it writes nothing. When it is done, its counts and safety checks show here, with ${isUndo ? "Undo for real" : "Write for real"}.`
          : isUndo ? `It puts back what job #${j.target} changed.` : "It's a real run: it writes the changes in steps, and you can undo it from History.";
      return [h("div.part", { "data-k": `job-${j.id}`, "data-v": jobNow(j) },
        head(title, j.stopping ? pill("Stopping", "warn") : statePill(j.state, j.reason), s),
        h("section.card.live",
          j.state === "pending" ? queueLine(j) : progressBlock(j),
          countRow(c, keysFor(j), modeOf(j))),
        h("p.say", what),
        pairLine(j),
        slot)];
    }

    const help = j.state === "paused" ? continueHelp(j) : null;
    if (j.state === "paused" && j.reason !== "operator") {
      const fix = fixButton(j);
      if (fix) actions.push(fix);
      if (help) { const a = againButton(j, slot); if (a) actions.push(a); }
      else if (!BY_ITSELF.includes(j.reason)) actions.push(continueButton(j, run));
      actions.push(stopButton(j, run));
    }

    if (j.can_continue) actions.push(carryOnButton(j, run));

    const tripped = p.checks.find((x) => x.state === "tripped");
    const written = j.written_as && j.written_as.state !== "failed" ? j.written_as : null;
    const dry = j.mode === "dry_run" && j.state === "done" && (isUndo || WRITABLE.has(j.kind));
    if (j.dismissed) actions.push(run("Put back", { kind: "o", icon: "undo" }, () => api(`jobs/${jid}/dismiss`, { dismissed: false })));
    else if (dry && !written && !(isUndo ? undoParts(c) === "changes nothing" : nothingToWrite(j))) actions.push(dismissButton(jid, run));
    if (canDelete(j)) actions.push(deleteButton(j, slot, () => { location.hash = "#/transfers"; }));
    if (!isUndo && j.mode === "dry_run" && WRITABLE.has(j.kind) && !j.dismissed) {
      const trashOff = j.trash && p.checks.some((x) => x.name === "trash_gate" && x.state === "tripped");
      const nothing = nothingToWrite(j);
      const reason = written ? `Already written for real as job #${written.id}.`
        : j.runaway === "ask" ? "First say whether the tags below are right."
        : j.runaway === "out" ? "You left a tag out, so a new dry run has to work out the rest."
        : trashOff ? "Trash rules are turned off in Siftar's settings."
        : tripped ? "A safety check stopped this dry run."
        : j.state !== "done" ? "The dry run didn't finish."
          : S.status.paused ? "Siftar is paused."
            : nothing ? "There is nothing to change." : null;
      why = j.state === "done" ? reason : null;
      if (written) actions.push(linkBtn(`Open real run #${written.id}`, `#/plan/${written.id}`, "o"));
      if (j.runaway === "out" && !written) { const a = againButton(j, slot); if (a) actions.push(a); }
      const w = btn("Write for real", { disabled: !p.can_write || !!reason, title: reason || undefined });
      w.addEventListener("click", () => act(w, slot, async () => {
        const yes = await confirmDialog(j.trash ? {
          title: `Apply these rules to ${j.instance}?`,
          body: [writeSentence(j), "Items go to Immich's trash, never deleted outright, and favourites are never touched. Immich empties its trash after a while, so undo soon if you change your mind."],
          ok: "Apply for real",
          danger: true,
          typeToConfirm: j.instance,
        } : j.move ? {
          title: `Move these to ${j.instance}?`,
          body: [writeSentence(j), `Each original goes to the trash on ${j.source} only after its copy on ${j.instance} checks out. Immich empties its trash after a while, so undo soon if you change your mind.`],
          ok: "Move for real",
          danger: true,
          typeToConfirm: j.instance,
        } : {
          title: `Write this to ${j.instance}?`,
          body: [writeSentence(j), "It runs in steps, pausing if a safety check trips. You can undo it from History."],
          ok: "Write for real",
        });
        if (!yes) return;
        const r = await api(`jobs/${jid}/write`, j.move || j.trash ? { confirm_target: j.instance } : {});
        location.hash = `#/plan/${r.job}`;
      }));
      actions.push(w);
    }

    if (isUndo && j.target && j.state === "done" && j.mode === "dry_run" && !j.dismissed) {
      const target = Number(j.target);
      const u = btn("Undo for real", { kind: "x", disabled: S.status.paused });
      u.addEventListener("click", () => act(u, slot, async () => {
        const yes = await confirmDialog({
          title: `Undo job #${target}?`,
          body: [c.originals_restored && !c.copies_trashed
            ? `Siftar takes ${num(c.originals_restored)} items out of the trash on ${j.instance} and puts back ${num((c.album_adds || 0) + (c.album_removes || 0))} album changes and ${num(c.fields_set || 0)} details.`
            : c.originals_restored
            ? `Siftar takes ${num(c.originals_restored)} originals out of the trash on the source server, then moves ${num(c.copies_trashed || 0)} copies to the trash on ${j.instance}.`
            : c.copies_trashed
            ? `Siftar moves ${num(c.copies_trashed)} copies to the trash on ${j.instance}. Nothing on the source changes.`
            : `Siftar ${undoParts(c)} on ${j.instance}. Anything you changed yourself since is left alone.`],
          ok: "Undo for real",
          danger: true,
        });
        if (!yes) return;
        await api(`jobs/${target}/undo`, { live: true });
        location.hash = "#/history";
      }));
      actions.push(u);
    }

    if (j.mode === "live" && ["done", "failed"].includes(j.state) && WRITABLE.has(j.kind) && j.kind !== "judge" && Object.keys(c).length) actions.push(linkBtn("Undo…", "#/history", "g"));

    const out = [headBar(title, ...actions)];
    const changes = ["tag", "reorganize"].includes(j.kind) && j.state === "done";
    if (j.dismissed) out.push(h("p.say", `You dismissed this dry run, so it no longer waits for you.${j.written_as ? "" : " Nothing from it was written."} Put back makes it ready to ${isUndo ? "undo" : "write"} again.${j.runaway === "ask" ? " Its question about a tag still waits for your answer, or for a newer dry run: until then Siftar writes no tags by the same rules." : ""}`));
    else if (changes) { /* the result card below says it */ }
    else if (j.state === "done" && looksOnly(j)) out.push(h("p.say", lookOnly(j) || "This job only looks. There is nothing to write."));
    else if (j.state === "done" && j.mode === "dry_run" && !isUndo) out.push(h("p.say", writeSentence(j)));
    else if (j.state === "done" && isUndo && j.mode === "dry_run") {
      out.push(h("p.say", c.originals_restored && !c.copies_trashed
        ? `If you undo job #${j.target}, Siftar takes ${num(c.originals_restored)} items out of the trash on ${j.instance}, as long as Immich still has them there, and puts back the other changes it made.`
        : c.originals_restored
        ? `If you undo job #${j.target}, Siftar first takes ${num(c.originals_restored)} originals out of the trash on the source server, then moves ${num(c.copies_trashed || 0)} copies it made to the trash on ${j.instance}.`
        : c.copies_trashed
        ? `If you undo job #${j.target}, Siftar moves ${num(c.copies_trashed)} copies it made to the trash on ${j.instance}. Immich keeps them there for a while, so they can still be restored. Items that were already there are left alone.`
        : `If you undo job #${j.target}, Siftar ${undoParts(c)} on ${j.instance}. Anything you changed yourself since is left alone.`));
    }
    else if (j.state === "paused") out.push(h("p.say", `Paused: ${reasonOf(j)}.`));
    else if (j.state === "failed") out.push(h("p.say", j.can_continue ? "You stopped this job. Continue goes on from where it was." : j.reason === "operator" ? "You stopped this job." : `This job stopped: ${reasonName(j.reason)}.`));
    else if (j.state === "done") out.push(h("p.say", isUndo ? `Done. Job #${j.target} is undone, except anything you changed yourself since.` : j.kind === "judge" ? "Done. Start a dry run of Tag photos to see what its answers change." : "Done. You can undo it from History."));
    if (j.no_continue) out.push(h("p.note", ERRORS[j.no_continue]));
    if (j.state === "paused" || j.can_continue) { const pb = progressBlock(j); if (pb) out.push(pb); }
    if (j.state === "paused") out.push(h("p.note.warn", pauseHelp(j)));
    const pl = pairLine(j);
    if (pl) out.push(pl);
    if (why) out.push(h("p.note", `Write for real is off: ${why}`));
    out.push(slot, runawayCard(j, p.runaway));

    const checked = (c.assets_changed || 0) + (c.assets_unchanged || 0) + (c.assets_failed || 0) + (c.assets_parked || 0);
    if (changes) {
      const flow = j.kind === "tag" && !checked && j.mode === "dry_run" ? await api(`steps?instance=${encodeURIComponent(j.instance)}`).catch(() => null) : null;
      out.push(resultCard(j, checked, p.groups), j.kind === "tag" ? zeroLine(j, flow, checked) : null);
    } else if (j.kind === "tag") {
      const flow = !checked && j.mode === "dry_run" && j.state === "done" ? await api(`steps?instance=${encodeURIComponent(j.instance)}`).catch(() => null) : null;
      out.push(zeroLine(j, flow, checked));
      out.push(h("div.g4", stat("Items checked", checked), stat(j.mode === "live" ? "Tags added" : "Tags to add", c.tags_added), stat(j.mode === "live" ? "Tags removed" : "Tags to remove", c.tags_removed), stat("Items unchanged", c.assets_unchanged)));
    } else if (j.kind === "transfer") {
      if (j.move) out.push(h("div.g4", stat("Items picked", c.picked), stat(j.mode === "live" ? "Items copied" : "Items to copy", j.mode === "live" ? c.copied : c.to_copy), stat(j.mode === "live" ? "Originals moved to trash" : "Originals to trash", j.mode === "live" ? c.moved : c.to_move), h("div.card.stat", h("i", "Size"), h("b", gb(j.mode === "live" ? c.megabytes_copied : c.megabytes_to_copy)))));
      else out.push(h("div.g4", stat("Items picked", c.picked), stat("Already on the target", c.already_there), stat(j.mode === "live" ? "Items copied" : "Items to copy", j.mode === "live" ? c.copied : c.to_copy), h("div.card.stat", h("i", "Size"), h("b", gb(j.mode === "live" ? c.megabytes_copied : c.megabytes_to_copy)))));
    } else if (j.kind === "speech") {
      out.push(h("div.g4", stat("Videos listened to", c.videos_listened),
        stat(j.mode === "live" ? "Speech added" : "Speech to add", (c.blocks_added || 0) + (c.blocks_replaced || 0)),
        stat("Silent or no sound", (c.videos_silent || 0) + (c.videos_no_sound || 0)),
        stat("Left as you had them", (c.blocks_changed_by_you || 0) + (c.blocks_removed_by_you || 0) + (c.assets_left_to_you || 0))));
    } else if (j.kind === "judge") {
      if (c.judge_needs_safety_model) out.push(h("p.note.warn", "No model with the child-safety labels is in use, so no picture could be shown to it. Switch one on in Models and use it in your tag mapping."));
      else if (c.judge_changes_nothing) out.push(h("p.note.warn", JUDGE_NO_EFFECT));
      out.push(h("div.g4", stat("Pictures looked at", (c.pictures_judged || 0) + (c.pictures_held || 0)),
        stat("Tags it agrees with", c.tags_both_say),
        stat("Tags it didn't confirm", c.tags_not_confirmed),
        stat(j.mode === "live" ? "Pictures stopped for safety" : "Pictures it would stop", c.pictures_held)));
    } else if (j.kind === "caption") {
      out.push(h("div.g4", stat("Pictures described", c.assets_read),
        stat(j.mode === "live" ? "Descriptions added" : "Descriptions to add", (c.blocks_added || 0) + (c.blocks_replaced || 0)),
        stat("Left as you had them", (c.blocks_changed_by_you || 0) + (c.blocks_removed_by_you || 0) + (c.assets_left_to_you || 0)),
        stat("Videos skipped", c.videos_skipped)));
    } else if (j.kind === "ocr") {
      out.push(h("div.g4", stat("Pictures read", c.assets_read), stat("With text", c.assets_with_text),
        stat(j.mode === "live" ? "Text added" : "Text to add", (c.blocks_added || 0) + (c.blocks_replaced || 0)),
        stat("Left as you had them", (c.blocks_changed_by_you || 0) + (c.blocks_removed_by_you || 0) + (c.assets_left_to_you || 0))));
    } else if (j.kind === "reorganize") {
      out.push(h("div.g4", stat("Items checked", checked), stat(j.mode === "live" ? "Items changed" : "Items to change", c.assets_changed), stat("Album additions", c.album_adds),
        j.trash ? stat("To the trash", j.mode === "live" ? c.trashed : c.to_trash)
          : (c.stacks_to_make || c.stacks_made) ? stat(j.mode === "live" ? "Stacks made" : "Stacks to make", j.mode === "live" ? c.stacks_made : c.stacks_to_make)
            : stat(j.mode === "live" ? "Details set" : "Details to set", c.fields_set)));
    }

    // Checks and counts: one line each while there is nothing to worry about.
    const lines = p.checks.filter((x) => !isUndo || x.name === "own_tags_only").map(checkFor);
    if (isUndo) lines.push(checkLine("ok", "Your own changes kept", "If you changed something yourself after Siftar did, the undo leaves it alone."));
    if (lines.length) {
      const asks = p.checks.some((x) => x.state === "ask");
      const warned = asks || p.checks.some((x) => x.state === "warn");
      const look = Boolean(tripped || warned);
      out.push(h("details.card.checks", { "data-fold": look ? "checks-look" : "checks", open: look },
        h("summary", icon(look ? "alert" : "shield"),
          h("b", tripped ? "A safety check stopped this" : warned ? (asks || p.checks.some((x) => x.name === "rule_drop") ? "Look at this before you write it" : "Nothing stopped this, but some items failed") : lines.length === 1 ? "The safety check passed" : `All ${num(lines.length)} safety checks passed`),
          h("span", lines.map((x) => x.querySelector("b").textContent).join(", "))),
        h("div.g2", ...lines)));
    }
    if (p.rules && p.rules.length) {
      out.push(h("section.card.line", h("h2", "Rules with more conditions"),
        h("dl.cts", ...p.rules.map((x) => h("div", h("dt", `Rule ${x.rule}`), h("dd.n", x.items ? items(x.items) : "nothing")))),
        p.rules.some((x) => !x.items) ? h("p.note", "A rule that matches nothing may have a place or camera spelled differently from Immich. Open a photo in Immich to see how it writes it.") : null));
    }
    const known = Object.keys(c).filter((k) => typeof c[k] === "number");
    const keys = known.filter((k) => c[k] > 0).sort();
    const zeros = known.length - keys.length;
    if (keys.length) {
      out.push(h("details.card.line", { "data-fold": "counts" },
        h("summary", icon("list"), h("b", "All counts"), h("span", one(keys.length, "count"))),
        h("dl.cts", ...keys.map((k) => h("div", h("dt", countName(k, modeOf(j))), h("dd.n", num(c[k]))))),
        zeros ? h("p.note", `${num(zeros)} other ${zeros === 1 ? "count is" : "counts are"} zero.`) : null));
    }
    out.push(h("p.note", `${looksOnly(j) ? "Ran" : j.mode === "live" ? "Real run" : "Dry run"} on ${j.instance}, ${when(j.updated_at)}. Counts only${p.groups.length ? ", with the group names from your tag mapping" : ""}${p.runaway?.tags.length ? " and the tags it asks about" : ""}: this page never shows your photos, or what is on them.`));
    return out;
  };

  // The result of a tag or rules run: what changes, how much of the library
  // that is, and for tags the groups they are in.
  const TOP_GROUPS = 6;
  function resultCard(j, checked, groups) {
    const c = j.counts || {};
    const did = j.mode === "live";
    const at = did ? 0 : 1;
    const own = CHANGES.filter((x) => c[x[at]]);
    if (!own.length) own.push(CHANGES[j.kind === "tag" ? 0 : 5]);
    const numbers = own.slice(0, 4).map((x) => {
      const n = c[x[at]] || 0;
      return h(LEAVES.has(x[0]) ? "div.num.cut" : "div.num.add", h("b", { "data-n": n }, num(n)),
        h("span", `${x[2] ? `${x[2]}${n === 1 ? "" : "s"} ` : ""}${did ? x[3] : x[4]}`));
    });
    const change = c.assets_changed || 0;
    const stay = c.assets_unchanged || 0;
    const part = h("i");
    part.style.width = `${(checked ? (change / checked) * 100 : 0).toFixed(1)}%`;
    const say = `${items(change)} ${did ? "changed" : change === 1 ? "changes" : "change"}`;
    const same = `${num(stay)} ${stay === 1 ? "stays" : "stay"} the same`;
    const left = !did && j.kind === "reorganize" ? writeSentence(j) : null;
    const top = (groups || []).slice(0, TOP_GROUPS);
    const rest = (groups || []).slice(TOP_GROUPS).reduce((n, g) => n + g[1], 0);
    if (rest) top.push(["Others", rest]);
    const most = Math.max(0, ...top.map((g) => g[1]));
    return h("section.card.result", { class: top.length ? "card result two" : "card result" },
      h("div.rows",
        h("div.nums", did ? h("span.tick", icon("check")) : null, ...numbers),
        h("div", h("div.split", { "aria-hidden": "true" }, part), h("div.keys", h("span.k1", say), h("span.k2", same))),
        h("p.note", did ? "Done. You can undo it any time from History."
          : `${left ? `${left} ` : ""}Nothing has been written to ${j.instance} yet. Tags and albums you made yourself are never touched, and you can undo it afterwards.`)),
      top.length ? h("div.groups", h("h2", did ? "Added, by group" : "To add, by group"), ...top.map(([name, n]) => {
        const fill = h("i");
        fill.style.width = `${((n / most) * 100).toFixed(1)}%`;
        return h("div.grp", h("span", name), h("div.gbar", { "aria-hidden": "true" }, fill), h("b.n", num(n)));
      })) : null);
  }

  // Tags that would go on nearly everything: which ones, and is that right?
  // Examples are links to Immich, so no picture comes to this page.
  function runawayCard(j, r) {
    if (!r || (!r.tags.length && !r.others.length)) return null;
    const slot = h("div.slot");
    const url = immichUrl(j.instance);
    const say = (label, opts, tag, answer) => {
      const b = btn(label, opts);
      b.addEventListener("click", () => act(b, slot, async () => {
        await api(`jobs/${j.id}/tag-answer`, { tag, answer });
        await refresh();
      }));
      return b;
    };
    const ANSWERED = { right: ["That's right", "ok"], out: ["Left out", "warn"] };
    const row = (t, i, asked) => {
      const share = asked && r.items ? t.items / r.items : 0;
      // Never "100%" for a tag that isn't on all of them.
      const pct = share === 1 ? 100 : Math.min(99, Math.round(share * 100));
      const lines = [];
      if (asked) {
        lines.push(h("span", j.mode === "live" ? `On ${num(t.items)} of the last ${items(r.items)}, ${pct}%.` : `Would go on ${num(t.items)} of ${items(r.items)}, ${pct}%.`));
        if (share <= r.ratio) lines.push(h("span.meta", "At one point it was on nearly every item so far, and a real run would stop there."));
        if (t.examples.length && url) {
          lines.push(h("details", { "data-fold": `examples-${j.id}-${i}` }, h("summary", "Look at examples"),
            h("ul", ...t.examples.map((id, n) => h("li", h("a", { href: `${url}/photos/${id}`, target: "_blank", rel: "noreferrer" }, `Example ${n + 1} in Immich`))))));
        }
      }
      return h("div.wait.airq", { "data-k": `runaway-${asked ? "a" : "o"}-${i}`, "data-v": JSON.stringify([j.id, t, r.items, url]) },
        h("div.t", h("b", t.tag), ...lines),
        h("div.acts", ...(t.answer ? [pill(...ANSWERED[t.answer]), say("Take back", { kind: "g" }, t.tag, null)]
          : [say("That's right", { kind: "o", icon: "check" }, t.tag, "right"), say("Leave this tag out", { kind: "g" }, t.tag, "out")])));
    };
    const single = r.tags.length === 1;
    const out = [];
    if (r.tags.length) {
      out.push(h("h2", `${single ? "One tag goes" : `${num(r.tags.length)} tags go`} on nearly everything${r.tags.some((t) => !t.answer) ? ". Is that right?" : ""}`),
        h("p.note", `It can be right if most of your photos have that in common. It can also mean that a model or your tag mapping is off. Your answer counts for ${j.instance} only.`),
        ...r.tags.map((t, i) => row(t, i, true)),
        h("p.note", "That's right: Siftar writes the tag and doesn't ask about it again. Leave this tag out: Siftar doesn't add it, and the next real run takes it off where Siftar put it before. That needs a new dry run."));
    }
    if (r.others.length) {
      out.push(h("details", { "data-fold": "runaway-others" }, h("summary", `Your ${r.tags.length ? "other " : ""}answers about tags on nearly everything (${num(r.others.length)})`),
        ...r.others.map((t, i) => row(t, i, false))));
    }
    out.push(slot);
    return h("section.card", ...out);
  }

  // What an undo dry run would do, in words, from its counts.
  function undoParts(c) {
    const parts = [];
    if (c.tags_removed) parts.push(`removes ${num(c.tags_removed)} tags`);
    if (c.tags_added) parts.push(`puts back ${num(c.tags_added)} tags`);
    const albums = (c.album_adds || 0) + (c.album_removes || 0);
    if (albums) parts.push(`reverses ${num(albums)} album changes`);
    if (c.fields_set) parts.push(`puts back ${num(c.fields_set)} details`);
    if (c.stacks_taken_apart) parts.push(`takes apart ${num(c.stacks_taken_apart)} stacks it made`);
    if (c.blocks_removed) parts.push(`takes its text back out of ${items(c.blocks_removed)}`);
    if (c.albums_renamed) parts.push(`gives ${num(c.albums_renamed)} ${c.albums_renamed === 1 ? "album its old name" : "albums their old names"} back`);
    if (c.albums_let_go) parts.push(`hands ${num(c.albums_let_go)} ${c.albums_let_go === 1 ? "album" : "albums"} back to you`);
    if (!parts.length) return "changes nothing";
    return parts.length === 1 ? parts[0] : `${parts.slice(0, -1).join(", ")} and ${parts[parts.length - 1]}`;
  }

  const items = (n) => `${num(n)} ${Number(n) === 1 ? "item" : "items"}`;

  function gb(mb) {
    const n = Number(mb) || 0;
    return n >= 1024 ? `${(n / 1024).toFixed(1)} GB` : `${num(n)} MB`;
  }

  const JUDGE_NO_EFFECT = "Right now this can't change any tag: every tag needs only one model. In your tag mapping, set min_sources = 2 for the groups or tags that get too many wrong tags. Then a tagger and the second opinion must agree.";

  function writeSentence(j) {
    const c = j.counts || {};
    if (j.kind === "ai_change") return "This practice run worked out what a change an AI app asked for would do. Nothing was written. You answer it in Settings > AI access.";
    if (j.kind === "fix") return `If you write this, Siftar takes ${num(c.tags_removed)} tags off and adds ${num(c.tags_added)} on ${j.instance}, as you picked on the Photos page.`;
    if (j.kind === "judge") {
      const held = c.pictures_held ? ` It would stop ${num(c.pictures_held)} of them because it saw, or couldn't rule out, someone under 18.` : "";
      return `This dry run asked about ${num((c.pictures_judged || 0) + (c.pictures_held || 0))} pictures as a sample.${held} If you write this, Siftar asks about every picture on ${j.instance} that a child-safety model has cleared, and keeps the answers for its own use. Tags change only with your next Tag photos run. A picture it stops loses its Siftar tags and text at once, and stays stopped.`;
    }
    if (j.kind === "transfer") {
      const there = c.already_there ? ` ${items(c.already_there)} already there, so not copied again.` : "";
      const by = j.picked_tags?.length ? ` tagged ${j.picked_tags.join(j.picked_any ? " or " : " and ")}` : "";
      const which = Array.isArray(j.carried_tags) ? ` (only ${j.carried_tags.join(", ")})` : "";
      const along = !j.carried_tags ? " Their tags stay behind."
        : ` It puts ${num(c.tags_added || 0)} of Siftar's tags on the copies${which}${c.tags_removed ? `, and takes ${num(c.tags_removed)} off copies whose original lost them` : ""}.`;
      const into = (j.into ? ` The copies go in the album "${j.into}".` : "") + along;
      if (j.move) {
        const kept = c.kept_on_source_motion ? ` ${items(c.kept_on_source_motion)} that are part of a live photo stay on ${j.source}.` : "";
        return `If you write this, Siftar copies ${items(c.to_copy)}${by} (${gb(c.megabytes_to_copy)}) from ${j.source} to ${j.instance}, checks each copy, then moves ${items(c.to_move)} to the trash on ${j.source}.${there}${into}${kept}`;
      }
      return `If you write this, Siftar copies ${items(c.to_copy)}${by} (${gb(c.megabytes_to_copy)}) from ${j.source} to ${j.instance}.${there}${into} Nothing on ${j.source} changes.`;
    }
    if (j.kind === "speech") {
      const n = (c.blocks_added || 0) + (c.blocks_replaced || 0);
      return `This dry run listened to ${num(c.assets_read)} videos as a sample. If you write this, Siftar listens to every video on ${j.instance} during the night window and puts what is said at the end of each one's description, in a block marked "Siftar: speech". In this sample that is ${items(n)}. What you wrote in a description is never changed, and nothing of what is said is kept by Siftar.`;
    }
    if (j.kind === "caption") {
      const n = (c.blocks_added || 0) + (c.blocks_replaced || 0);
      return `This dry run described ${num(c.assets_read)} pictures as a sample. If you write this, Siftar describes every picture on ${j.instance} during the night window and puts the description at the end of each one's description, in a block marked "Siftar: description". In this sample that is ${items(n)}. What you wrote in a description is never changed, and nothing of the descriptions is kept by Siftar.`;
    }
    if (j.kind === "ocr") {
      const n = (c.blocks_added || 0) + (c.blocks_replaced || 0);
      return `This dry run read ${num(c.assets_read)} pictures as a sample. If you write this, Siftar reads every picture it is set to read on ${j.instance} and puts the text it finds at the end of each one's description, in a block marked "Siftar: text in picture". In this sample that is ${items(n)}. What you wrote in a description is never changed, and nothing of the text is kept by Siftar.`;
    }
    if (j.kind === "reorganize") {
      const bin = j.trash ? ` ${items(c.to_trash)} ${c.to_trash === 1 ? "goes" : "go"} to the trash${c.trash_skipped_favorite ? `, and ${c.trash_skipped_favorite === 1 ? "1 favourite stays where it is" : `${num(c.trash_skipped_favorite)} favourites stay where they are`}` : ""}.` : "";
      const stacks = c.stacks_to_make ? ` It also makes ${num(c.stacks_to_make)} ${c.stacks_to_make === 1 ? "stack" : "stacks"} from ${items(c.items_to_stack)}${c.dup_stacks_to_make ? `, ${num(c.dup_stacks_to_make)} of them from duplicates Immich found` : " taken close together"}.` : "";
      const merges = c.items_to_merge ? ` ${items(c.items_to_merge)} move between Siftar albums.` : "";
      const named = (c.albums_to_rename || c.albums_to_adopt) ? ` ${[c.albums_to_rename ? `${num(c.albums_to_rename)} renamed` : "", c.albums_to_adopt ? `${num(c.albums_to_adopt)} of yours handed to Siftar` : ""].filter(Boolean).join(", ")}.` : "";
      return `If you write this, Siftar changes ${num(c.assets_changed)} items on ${j.instance}: ${num(c.album_adds)} album additions, ${num(c.album_removes)} removals and ${num(c.fields_set)} details set.${bin}${stacks}${merges}${named ? ` Albums:${named}` : ""}`;
    }
    return `If you write this, Siftar adds ${num(c.tags_added)} tags to ${num(c.assets_changed)} items on ${j.instance} and removes ${num(c.tags_removed)}.`;
  }

  function checkFor(x) {
    switch (x.name) {
      case "rule_drop":
        return checkLine("warn", "A rule lost most of its items", `${cap(ruleList(x.rules))} ${x.rules.length === 1 ? "matches" : "match"} less than half of the items of the last real run. The real run stops and asks you first.`);
      case "same_tag":
        return checkLine(x.state === "ask" ? "warn" : x.state, "Runaway-tag check", x.state === "tripped"
          ? `One tag would go on more than ${Math.round(x.threshold * 100)}% of items, so this stopped.`
          : x.state === "ask" ? `A tag would go on more than ${Math.round(x.threshold * 100)}% of items. Say whether that is right before you write it.`
          : `A real run stops if one tag would go on more than ${Math.round(x.threshold * 100)}% of items and you haven't said that is right.`);
      case "safety_filter":
        return checkLine("ok", "Child-safety filter", `Always on. ${num(x.value)} items dropped.`);
      case "same_text":
        return checkLine(x.state, "Runaway-text check", x.state === "tripped"
          ? `The same text would go on more than ${Math.round(x.threshold * 100)}% of items, so this stopped.`
          : `Stops if the same text would go on more than ${Math.round(x.threshold * 100)}% of items.`);
      case "your_text_kept":
        return checkLine("ok", "Your descriptions kept", `Siftar only adds its own marked block. ${num(x.value)} descriptions where you changed Siftar's text are left alone.`);
      case "night_window_speech":
        return checkLine("ok", "Night window", `Written runs happen only between ${x.window}, and pause when the night ends. ${num(x.silent)} videos with no speech to hear left alone. ${num(x.pictures_skipped)} pictures skipped: videos only.`);
      case "night_window":
        return checkLine("ok", "Night window", `Written runs happen only between ${x.window}, and pause when the night ends. ${num(x.videos_skipped)} videos skipped: pictures only.`);
      case "judge_cleared":
        return checkLine("ok", "Only cleared pictures are shown to it", `Every active model with the child-safety labels must have checked a picture first, and flagged nothing. ${num(x.value)} pictures without that were left out.`);
      case "judge_holds":
        return checkLine(x.state === "tripped" ? "tripped" : "ok", "It checks for minors too", `If it sees someone who could be under 18, or can't tell, the picture ${x.live ? "is stopped" : "would be stopped"} for good. ${num(x.value)} of ${num(x.seen)} here. If more than 1 in 5 are stopped, the job pauses so you can look.`);
      case "judge_not_alone":
        return checkLine("ok", "Never adds a tag by itself", "Its answer counts beside your other models. A tag that only a second opinion backs is left out, unless your tag mapping lists that tag under [judge_alone].");
      case "sample":
        return checkLine("ok", "A sample", `A dry run reads ${num(x.value)} ${x.what || "pictures"}, not all of them, because reading takes real work. Writing reads them all.`);
      case "own_tags_only":
        return checkLine("ok", "Only Siftar's own tags", "Tags and albums you made yourself are never changed.");
      case "failed_items":
        return checkLine(x.state, "Failed items left out", `${num(x.value)} items couldn't be read and are left out. They are tried again later.`);
      case "copy_only":
        return checkLine("ok", "Copy only", "Nothing on the source server is changed or deleted. Each copy is checked against the original, byte for byte.");
      case "trash_gate":
        return checkLine(x.state === "tripped" ? "tripped" : "ok", "Trash rules switched on", x.state === "tripped"
          ? `${num(x.value)} items would go to the trash, but trash rules are off. Turn on allow_trash in the rules part of Siftar's settings to use them.`
          : `${num(x.value)} items go to Immich's trash, never deleted outright. You type the server's name before it runs.`);
      case "favorites_kept":
        return checkLine("ok", "Favourites are never trashed", `Favourites that match a trash rule stay where they are: ${num(x.value)}.`);
      case "move_gate":
        return checkLine("ok", "Copy checked before removal", `An original goes to the trash on the source only after its copy checks out, byte for byte. ${num(x.value)} originals in all. Nothing is deleted outright.`);
      case "album_gate": {
        const bits = [];
        if (x.value) bits.push(`${items(x.value)} move between Siftar albums`);
        if (x.adopt) bits.push(`${num(x.adopt)} of your albums ${x.adopt === 1 ? "is" : "are"} handed to Siftar`);
        if (x.rename) bits.push(`${num(x.rename)} ${x.rename === 1 ? "album is" : "albums are"} renamed`);
        const empty = x.empty ? ` ${num(x.empty)} empty Siftar ${x.empty === 1 ? "album stays" : "albums stay"} behind; Siftar never deletes albums.` : "";
        return checkLine("on", "Album clean-ups", `${bits.length ? `${bits.join(", ")}.` : "Nothing to move."} At most ${num(x.threshold)} moves per run, then it pauses so you can look. Undo puts every item back.${empty}`);
      }
      case "destructive_cap":
        return checkLine("ok", "Limit on removals", `Pauses after ${num(x.threshold)} removals in one run, so you can look before it goes on.`);
      case "target_space":
        return checkLine(x.state, "Space on the target", x.state === "tripped"
          ? `Only ${gb(x.value)} free, not enough for this copy plus the safety margin.`
          : `${gb(x.value)} free. Siftar stops before it gets too full.`);
      case "locked_stay":
        return checkLine("ok", "Locked folder stays put", `Items in the locked folder are never copied. ${num(x.value)} left out.`);
      default:
        return checkLine(x.state === "tripped" ? "tripped" : "ok", words(x.name), null);
    }
  }

  // -------------------------------------------------------------- history

  let historyFilter = "all";
  let historyPages = 0; // older pages asked for with "Show older changes"
  const isUndone = (b) => b.undoable > 0 && b.undone >= b.undoable;

  function dayName(day) {
    const d = new Date(`${day}T12:00:00Z`);
    return Number.isNaN(d.getTime()) ? day : d.toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" });
  }

  // Undo a day of tag new uploads, or of sorting them: a dry run of every batch first (newest
  // first), then one confirm with the summed counts, then the real undo.
  async function undoDay(b, slot) {
    const sorting = b.of === "reorganize";
    const path = `${sorting ? "autorules" : "autotag"}/${b.instance}/undo-day`;
    const ok = await confirmDialog({
      title: `Undo ${autoName(b.of).toLowerCase()} on ${b.instance}, ${dayName(b.day)}?`,
      body: [`First Siftar works out what undoing these ${num(b.jobs.length)} batches would change, as a dry run. You then confirm it.`],
      ok: "Start undo dry run",
    });
    if (!ok) return false;
    const r = await api(path, { day: b.day, live: false });
    slot.replaceChildren(h("p.note", "Working out the undo…"));
    let runs = [];
    for (let tries = 0; tries < 600; tries++) {
      runs = await Promise.all(r.jobs.map((id) => api(`jobs/${id}`)));
      if (runs.every((j) => j.state !== "pending" && j.state !== "running")) break;
      await new Promise((res) => setTimeout(res, 1000));
    }
    slot.replaceChildren();
    if (runs.some((j) => j.state !== "done")) {
      slot.replaceChildren(h("p.note", "The undo dry run didn't finish. Look at it in Jobs."));
      return false;
    }
    const c = {};
    for (const j of runs) for (const [k, v] of Object.entries(j.counts || {})) if (typeof v === "number") c[k] = (c[k] || 0) + v;
    const yes = await confirmDialog({
      title: `Undo ${num(b.jobs.length)} batches for real?`,
      body: [
        `Siftar ${undoParts(c)} on ${b.instance}, newest batch first. Anything you changed yourself since is left alone${c.undo_conflicts ? ` (${num(c.undo_conflicts)} changes)` : ""}.`,
        r.items_sorted_by_rules ? `Your rules have sorted ${items(r.items_sorted_by_rules)} of these since. Their albums, archive, favourite and rating stay as they are. To take those back too, undo Sort new uploads for that day as well.` : null,
      ].filter(Boolean),
      ok: "Undo for real",
      danger: true,
    });
    if (!yes) return false;
    await api(path, { day: b.day, live: true });
    return true;
  }

  const SINGLE = { tags: "tag", albums: "album", stacks: "stack", copies: "copy", details: "detail" };
  const actionWords = (a, n) => `${num(n)} ${Number(n) === 1 ? (ACTIONS[a] || words(a)).replace(/^\w+/, (x) => SINGLE[x] || x) : ACTIONS[a] || words(a)}`;

  SCREENS.history = async () => {
    const hist = await api("history");
    let more = hist.more;
    for (let n = 1; more && n <= historyPages; n += 1) {
      const older = await api(`history?page=${n}`);
      hist.batches.push(...older.batches);
      more = older.more;
    }
    const chips = h("div.chips", { role: "group", "aria-label": "Show" },
      ...[["all", "All"], ["tag", "Tags"], ["reorganize", "Albums and details"], ["transfer", "Copies and moves"], ["undone", "Undone"]].map(([k, label]) =>
        h(historyFilter === k ? "button.chip.cur" : "button.chip", {
          type: "button", "aria-pressed": historyFilter === k ? "true" : "false",
          onclick: () => { historyFilter = k; render(false); },
        }, label)));
    const rows = hist.batches.filter((b) => {
      if (historyFilter === "undone") return isUndone(b);
      if (historyFilter === "tag" && b.kind === "fix") return true;
      if (["tag", "reorganize", "transfer"].includes(historyFilter)) return b.kind === historyFilter;
      return true;
    }).filter((b) => matches(kindName(b.kind), `#${b.job}`));
    const out = [head("History and undo"), chips];
    if (!rows.length) {
      out.push(card(null, h("p.say", hist.batches.length ? "Nothing matches." : "Nothing to undo yet.")));
    } else {
      const slot = h("div.slot");
      const tbody = h("tbody");
      for (const b of rows) {
        const j = { ...b, id: b.job, auto: false };
        const changes = Object.entries(b.changes).map(([a, n]) => actionWords(a, n)).join(", ");
        let cell;
        if (b.auto) {
          if (b.kind === "undo") cell = null;
          else if (isUndone(b)) cell = pill("Undone", "ok");
          else {
            const u = btn("Undo this day", { kind: "g", icon: "undo" });
            u.addEventListener("click", () => act(u, slot, async () => {
              if (await undoDay(b, slot)) render(true);
            }));
            cell = u;
          }
          add(tbody, [h("tr",
            h("td", when(b.at)),
            h("td", `${b.kind === "undo" ? `Undo of ${autoName(b.of).toLowerCase()}` : autoName(b.of)} on ${b.instance}, ${dayName(b.day)}: ${num(b.jobs.length)} ${b.jobs.length === 1 ? "batch" : "batches"}`),
            h("td.n", changes),
            h("td.r", b.undone && !isUndone(b) ? pill(`${num(b.undone)} undone`) : null, " ", cell))]);
          continue;
        }
        if (isUndone(b)) cell = pill("Undone", "ok");
        else if (["undo", "model_delete"].includes(b.kind) || b.mode !== "live") cell = null;
        else {
          const u = btn(["model_switch", "learn"].includes(b.kind) ? "Switch back" : "Undo job", { kind: "g", icon: "undo" });
          u.addEventListener("click", () => act(u, slot, async () => {
            if (b.kind === "model_switch") {
              if (await switchBack(j.id)) render(true);
              return;
            }
            if (b.kind === "learn") {
              if (await learnedBack(j.id)) render(true);
              return;
            }
            const yes = await confirmDialog({
              title: `Undo ${jobTitle(j)}?`,
              body: [`First Siftar works out what the undo would change, as a dry run on ${j.move ? `${j.source} and ${j.instance}` : j.instance}. You then confirm it.`],
              ok: "Start undo dry run",
            });
            if (!yes) return;
            const r = await api(`jobs/${j.id}/undo`, { live: false });
            location.hash = `#/plan/${r.job}`;
          }));
          cell = u;
        }
        add(tbody, [h("tr",
          h("td", when(b.at)),
          h("td", h("a", { href: `#/plan/${b.job}` }, jobTitle(j)), ["model_switch", "model_delete"].includes(b.kind) ? "" : ` on ${b.instance}`, b.batches > 1 ? `, ${num(b.batches)} batches` : ""),
          h("td.n", changes),
          h("td.r", b.undone && !isUndone(b) ? pill(`${num(b.undone)} undone`) : null, " ", cell))]);
      }
      out.push(h("section.card", h("div.scroll", h("table.hist",
        h("thead", h("tr", h("th", "When"), h("th", "What"), h("th", "Change"), h("th.r", h("span", "Undo")))),
        tbody))), slot);
    }
    if (more) {
      const wait = h("div.slot");
      const b = btn("Show older changes", { kind: "g" });
      b.addEventListener("click", () => act(b, wait, async () => { historyPages += 1; await render(false); }));
      out.push(h("div.more", b), wait);
    }
    out.push(h("p.note", "Undo puts back what Siftar changed, a whole job at a time. Anything you changed yourself since is left alone and counted."));
    return out;
  };

  // ---------------------------------------------------------------- rules
  // The rules editor. Edits stay in RE (this tab only) until Save, which
  // checks them on the server, keeps the old file as a backup, and goes
  // straight into a dry run. Tag suggestions come only from the operator's
  // own tag mapping, sent by the API.

  const PROBLEMS = {
    title: "Give the rule a name: letters, numbers and simple punctuation, up to 64 characters.",
    title_taken: "Another rule already has this name.",
    needs_tags: "Add at least one tag under \u201cany of these\u201d or \u201call of these\u201d.",
    tag_format: "Tags look like Group/Name, for example Scene/Beach.",
    tag_group_unknown: "A tag here uses a group that isn't in your tag mapping, so no item would ever have it.",
    type: "Pick photos, videos, or both.",
    album_name: "Album names use letters, numbers and simple punctuation, up to 64 characters.",
    rating_range: "Ratings go from 0 to 5.",
    person_link: "Open the person in Immich and paste the address of their page here.",
    person_server: "People belong to one of your Immich servers. Remove them and add them again with that server chosen.",
    place_name: "A place has up to 100 characters.",
    camera_name: "A camera has up to 100 characters.",
    date_format: "Pick a day, or leave it empty.",
    date_order: "The first day comes after the last one.",
    trash_more: "A rule that moves items to the trash can't ask for people, places or \u201cin none of my albums\u201d. Those can change by themselves.",
    share_range: "Choose how much of the video the tags must show in.",
    needs_action: "Pick at least one thing for the rule to do.",
    trash_alone: "Moving to the trash goes in a rule of its own, with nothing else to do.",
    trash_off: "Trash rules are turned off in Siftar's settings, so this one can't be added or changed.",
    not_a_rule: "Something in this rule isn't valid.",
    too_many: "That's more rules than Siftar allows (500).",
    album_action: "Fill in both names. The new name must be different from the old one.",
    album_allow: "Tick the box to say you understand what this does.",
    album_link: "Paste the album's link from Immich, or its id.",
    album_twice: "An album can only be renamed or merged once, and each of your albums adopted once.",
    album_loop: "These renames and merges go round in a circle.",
    duplicates_choice: "Pick stack, or an album name, for duplicates.",
  };
  const problemWords = (c) => PROBLEMS[c] || PROBLEMS.not_a_rule;

  // The editor's state survives the page's 5-second refresh.
  const RE = { base: undefined, rules: null, sel: 0, dirty: false, problems: [], stackS: 10, albums: [], dups: null };

  const copyAlbums = (list) => (list || []).map((a) => ({ ...a, merge: a.merge ? [...a.merge] : undefined, enabled: a.enabled !== false }));

  // Album clean-ups as the server wants them: only the fields their kind uses.
  function albumPayload(list) {
    return list.map((a) => {
      const keys = a.rename !== undefined ? ["rename", "to"] : a.merge !== undefined ? ["merge", "into", "allow"] : ["adopt", "name", "allow"];
      const out = {};
      for (const k of keys) {
        const v = a[k];
        if (k === "merge") out.merge = (v || []).map((x) => x.trim()).filter(Boolean);
        else if (k === "allow") out.allow = !!v;
        else out[k] = (v || "").trim();
      }
      if (!a.enabled) out.enabled = false;
      return out;
    });
  }

  const blankRule = (n) => ({ title: n > 1 ? `New rule ${n}` : "New rule", enabled: true, when: { any: [], all: [], none: [], people: [], places: [], cameras: [] }, then: {} });

  function copyRules(list) {
    return list.map((r) => ({
      title: r.title,
      enabled: r.enabled !== false,
      when: { any: [...(r.when.any || [])], all: [...(r.when.all || [])], none: [...(r.when.none || [])], ...(r.when.type ? { type: r.when.type } : {}), ...(r.when.share ? { share: r.when.share } : {}),
        people: [...(r.when.people || [])], places: [...(r.when.places || [])], cameras: [...(r.when.cameras || [])],
        ...Object.fromEntries(["server", "taken_from", "taken_to", "in_no_album"].filter((k) => r.when[k]).map((k) => [k, r.when[k]])) },
      then: { ...r.then },
    }));
  }

  // What goes to the server: only what the rule sets.
  function payload(list) {
    return list.map((r) => {
      const when = {};
      for (const k of ["any", "all", "none", "people", "places", "cameras"]) if (r.when[k].length) when[k] = r.when[k];
      for (const k of ["taken_from", "taken_to", "in_no_album"]) if (r.when[k]) when[k] = r.when[k];
      if (when.people) when.server = r.when.server;
      if (r.when.type) when.type = r.when.type;
      if (r.when.share && r.when.type !== "image") when.share = r.when.share;
      const then = {};
      for (const [k, v] of Object.entries(r.then)) {
        if (v === undefined || v === null || v === "") continue;
        if ((k === "trash" || k === "stack") && v !== true) continue;
        then[k] = v;
      }
      const out = { title: r.title.trim(), when, then };
      if (!r.enabled) out.enabled = false;
      return out;
    });
  }

  const TAG_RE = /^[A-Za-z0-9][A-Za-z0-9 _.+'()&:-]{0,63}(\/[A-Za-z0-9][A-Za-z0-9 _.+'()&:-]{0,63}){1,3}$/;

  // How much of a video a rule's tags must show in, in plain words.
  const SHARES = [["0.25", "at least a quarter of the video"], ["0.5", "at least half of the video"], ["0.75", "at least three quarters of the video"], ["1", "the whole video"]];

  function shareWords(v) {
    const hit = SHARES.find(([k]) => Number(k) === Number(v));
    return hit ? hit[1] : `at least ${Math.round(Number(v) * 100)}% of the video`;
  }

  function shareOptions(v) {
    const opts = [["", "any part of the video"], ...SHARES];
    if (v && !SHARES.some(([k]) => Number(k) === Number(v))) opts.push([String(v), shareWords(v)]);
    return opts;
  }

  function switchBox(id, checked, label, onchange, disabled) {
    return h("label.sw", { for: id },
      h("input", { id, type: "checkbox", role: "switch", checked, disabled, onchange: (e) => onchange(e.target.checked) }),
      h("span.track", { "aria-hidden": "true" }),
      h("span.lbl", label));
  }

  SCREENS.rules = async () => {
    let r;
    let lastDry = null;
    let dups = null;
    try {
      [r, dups, lastDry] = await Promise.all([
        api("rules"),
        instanceId() ? api(`dup-videos?instance=${encodeURIComponent(instanceId())}`).catch(() => null) : null,
        jobs().then((l) => l.find((j) => j.kind === "reorganize" && j.mode === "dry_run" && j.instance === instanceId())).catch(() => null),
      ]);
    } catch (e) {
      return [head("Rules"), errorLine(e, () => render(true))];
    }
    const serverChanged = RE.dirty && RE.base !== undefined && RE.base !== r.version;
    if (!RE.dirty || RE.rules === null) {
      RE.base = r.version;
      RE.rules = copyRules(r.rules || []);
      RE.albums = copyAlbums(r.albums);
      RE.dups = r.duplicates ? { ...r.duplicates } : null;
      RE.stackS = r.stack_within_s || 10;
      RE.problems = [];
      RE.sel = Math.min(RE.sel, Math.max(0, RE.rules.length - 1));
    }
    const vocab = r.vocab || { present: false, tags: [], groups: [] };
    const allowTrash = !!r.allow_trash;
    const wasTrash = new Set((r.rules || []).filter((x) => x.then.trash).map((x) => x.title));
    const slot = h("div.slot");
    const body = h("div.rows");
    const listId = "rule-tags";

    const dry = btn("Dry run", { kind: "g", icon: "flask", disabled: !S.status.instances.length || !r.present || RE.dirty || r.invalid,
      title: RE.dirty ? "Save first, or discard your changes" : undefined });
    dry.addEventListener("click", () => act(dry, slot, async () => {
      const res = await api("jobs", { kind: "rules", instance: instanceId() });
      location.hash = `#/plan/${res.job}`;
    }));
    const discard = btn("Discard changes", { kind: "g", disabled: !RE.dirty });
    discard.addEventListener("click", async () => {
      const yes = await confirmDialog({ title: "Discard your changes?", body: "The rules go back to what is in the rules file now.", ok: "Discard", danger: true });
      if (!yes) return;
      RE.dirty = false;
      RE.rules = null;
      render(false);
    });
    const save = btn("Save and dry run", { icon: "save", disabled: !RE.dirty || !S.status.instances.length });
    save.addEventListener("click", () => act(save, slot, async () => {
      const rules = payload(RE.rules);
      const extra = { albums: albumPayload(RE.albums), duplicates: RE.dups };
      const chk = await api("rules/check", { rules, stack_within_s: RE.stackS, ...extra });
      RE.problems = chk.problems || [];
      if (!chk.ok) {
        const first = RE.problems.find((p) => Number.isInteger(p.rule));
        if (first) RE.sel = first.rule;
        paint();
        const loose = RE.problems.find((p) => !Number.isInteger(p.rule) && !Number.isInteger(p.album) && p.album !== null);
        throw new ApiError(loose ? loose.code : RE.problems.some((p) => "album" in p) ? "album_invalid" : "rule_invalid", 422);
      }
      const s = chk.summary;
      const parts = [];
      if (s.added) parts.push(`${num(s.added)} new`);
      if (s.changed) parts.push(`${num(s.changed)} changed`);
      if (s.moved) parts.push(`${num(s.moved)} moved`);
      if (s.removed) parts.push(`${num(s.removed)} removed`);
      if (s.settings_changed) parts.push("stack gap changed");
      if (s.album_rules_changed) parts.push("album clean-ups changed");
      if (s.duplicates_changed) parts.push("duplicates setting changed");
      const yes = await confirmDialog({
        title: "Save these rules?",
        body: [
          h("p.say", `This saves ${num(s.rules)} ${s.rules === 1 ? "rule" : "rules"}${parts.length ? `: ${parts.join(", ")}` : ""}.${s.off ? ` ${num(s.off)} switched off.` : ""}`),
          h("p.say", `Siftar keeps the current rules file as a backup, so you can undo this save. Then it does a dry run on ${instanceId()}. Nothing changes in Immich until you press Write for real.`),
        ],
        ok: "Save and dry run",
      });
      if (!yes) return;
      let res;
      try {
        res = await api("rules", { base: RE.base, rules, stack_within_s: RE.stackS, ...extra, instance: instanceId() });
      } catch (e) {
        if (e.problems) { RE.problems = e.problems; paint(); }
        throw e;
      }
      RE.dirty = false;
      RE.rules = null;
      location.hash = `#/plan/${res.job}`;
    }));

    const touch = () => {
      RE.dirty = true;
      RE.problems = [];
      save.disabled = !S.status.instances.length;
      discard.disabled = false;
      dry.disabled = true;
      dry.title = "Save first, or discard your changes";
    };

    // The rows slide to their new places, so it's clear what went where. way
    // is the button that did it: it keeps the focus, for the next press.
    function reorder(from, to, way) {
      if (to < 0 || to >= RE.rules.length || from === to) return;
      const order = RE.rules.map((_, i) => i);
      const [i] = order.splice(from, 1);
      order.splice(to, 0, i);
      slideRows(() => [...body.querySelectorAll(".rl li[data-at]")], (at) => order.indexOf(at), () => {
        const [x] = RE.rules.splice(from, 1);
        RE.rules.splice(to, 0, x);
        RE.sel = to;
        touch();
        paint();
      });
      const row = way && body.querySelector(`.rl li[data-at="${to}"]`);
      if (row) (row.querySelector(`[data-way="${way}"]:not(:disabled)`) || row.querySelector(".pick")).focus();
    }

    // One rule in a few words: "Beach, not Screenshot, videos only".
    const short = (t) => t.split("/").pop();
    function gist(x) {
      const w = x.when;
      const t = x.then;
      const iff = [w.all && w.all.length ? w.all.map(short).join(" and ") : "", w.any && w.any.length ? w.any.map(short).join(" or ") : "", w.none && w.none.length ? `not ${w.none.map(short).join(" or ")}` : ""].filter(Boolean).join(", ");
      const kind = [w.type === "video" ? "videos only" : w.type === "image" ? "photos only" : "",
        w.share && w.type !== "image" ? `${w.type === "video" ? "" : "on videos "}in ${shareWords(w.share)}` : ""].filter(Boolean).join(", ");
      const from = w.taken_from ? `from ${dayName(w.taken_from)}` : "";
      const to = w.taken_to ? `until ${dayName(w.taken_to)}` : "";
      const more = [w.people && w.people.length ? `${w.people.length === 1 ? "one person" : `any of ${num(w.people.length)} people`} on ${w.server}` : "",
        w.places && w.places.length ? `in ${w.places.join(" or ")}` : "", w.cameras && w.cameras.length ? `with ${w.cameras.join(" or ")}` : "",
        `${from} ${to}`.trim(), w.in_no_album ? "in none of your albums" : ""].filter(Boolean).join(", ");
      const does = [t.album ? `album ${t.album}` : "", t.archive === true ? "archive" : t.archive === false ? "unarchive" : "", t.favorite === true ? "favourite" : t.favorite === false ? "not favourite" : "", t.rating !== undefined && t.rating !== null ? one(t.rating, "star") : "", t.stack ? "stack" : "", t.trash ? (allowTrash ? "to the trash" : "to the trash (turned off)") : ""].filter(Boolean).join(", ");
      return h("span.gist", iff || "No tags yet", kind ? `, ${kind}` : "", more ? `, ${more}` : "", icon("next"), does || "nothing yet");
    }

    function rulesCard() {
      const ol = h("ol.rl", { "aria-label": "Your rules, in order" });
      let dragFrom = null;
      RE.rules.forEach((x, i) => {
        if (!matches(x.title, ...x.when.any, ...x.when.all)) return;
        const bad = RE.problems.some((p) => p.rule === i);
        const li = h(`li${i === RE.sel ? ".cur" : ""}${x.enabled ? "" : ".off"}`, { draggable: "true", "data-at": i },
          h("span.h", { title: "Drag to reorder" }, icon("drag")),
          h("button.pick", { type: "button", "aria-current": i === RE.sel ? "true" : null, onclick: () => { RE.sel = i; RE.more = undefined; paint(); body.querySelector(`.rl li[data-at="${i}"] .pick`)?.focus(); } },
            h("span.nr.n", `${i + 1}`), h("span.two", h("b", x.title || "Untitled"), gist(x)),
            bad ? h("span.pill.err", { title: "Needs fixing" }, icon("alert"), h("span.vh", "Needs fixing")) : null,
            x.enabled ? null : h("span.pill", "Off")),
          h("button.icon-btn.sm", { type: "button", "aria-label": `Move ${x.title} up`, "data-way": "up", disabled: i === 0, onclick: () => reorder(i, i - 1, "up") }, icon("up")),
          h("button.icon-btn.sm", { type: "button", "aria-label": `Move ${x.title} down`, "data-way": "down", disabled: i === RE.rules.length - 1, onclick: () => reorder(i, i + 1, "down") }, icon("down")),
          switchBox(`rl-on-${i}`, x.enabled, h("span.vh", `${x.title} on`), (v) => { x.enabled = v; touch(); paint(); }));
        li.addEventListener("dragstart", (e) => { dragFrom = i; e.dataTransfer.effectAllowed = "move"; e.dataTransfer.setData("text/plain", String(i)); });
        li.addEventListener("dragover", (e) => { e.preventDefault(); li.classList.add("over"); });
        li.addEventListener("dragleave", () => li.classList.remove("over"));
        li.addEventListener("drop", (e) => { e.preventDefault(); li.classList.remove("over"); if (dragFrom !== null) reorder(dragFrom, i); });
        add(ol, [li]);
      });
      const addBtn = btn("Add rule", { kind: "o", icon: "plus", onclick: () => {
        let n = 1;
        while (RE.rules.some((x) => x.title === blankRule(n).title)) n += 1;
        RE.rules.push(blankRule(n));
        RE.sel = RE.rules.length - 1;
        touch();
        paint();
        document.getElementById("re-title")?.select();
      } });
      return h("section.card",
        h("h2", "Your rules, in order"),
        RE.rules.length ? ol : h("p.note", "No rules yet."),
        h("div.head", addBtn),
        h("p.note", "When two rules set the same thing, the higher one wins. Drag a rule, or use the arrows, to change the order."));
    }

    const tagEntry = {
      list: listId, placeholder: "Add a tag, like Scene/Beach",
      check: (v) => (!TAG_RE.test(v) ? "tag_format" : vocab.present && !vocab.groups.includes(v.split("/")[0]) ? "tag_group_unknown" : null),
    };

    // A list of short entries. opt.read turns what was typed into the entry,
    // opt.check says what is wrong with it, opt.show how it looks in the list.
    function chipField(rule, key, label, hint, opt = tagEntry) {
      const id = `re-${key}`;
      const errId = `${id}-err`;
      const input = h("input.in", { id, type: "text", list: opt.list, maxlength: opt.max, disabled: opt.off, autocomplete: "off", spellcheck: "false", placeholder: opt.placeholder, "aria-describedby": errId });
      const err = h("p.note.err", { id: errId, role: "status" });
      const addOne = () => {
        const typed = input.value.trim();
        if (!typed) return;
        const v = opt.read ? opt.read(typed) : typed;
        const wrong = opt.check ? opt.check(v) : null;
        if (wrong) { err.textContent = PROBLEMS[wrong]; return; }
        if (!rule.when[key].includes(v)) rule.when[key].push(v);
        if (opt.added) opt.added();
        touch();
        paint();
        document.getElementById(id)?.focus();
      };
      input.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); addOne(); } });
      const chips = h("div.tags", ...rule.when[key].map((t, j) => h("span.tag.x", opt.show ? opt.show(t, j) : t,
        h("button", { type: "button", "aria-label": `Remove ${opt.name ? opt.name(j) : t}`, onclick: () => { rule.when[key].splice(j, 1); touch(); paint(); document.getElementById(id)?.focus(); } }, icon("x")))));
      const probs = RE.problems.filter((p) => p.rule === RE.sel && p.field === key);
      return h("div.blk",
        h("label.f", { for: id }, label),
        rule.when[key].length ? chips : null,
        h("div.row", input, btn("Add", { kind: "g", disabled: opt.off, onclick: addOne })),
        hint ? h("p.note", hint) : null,
        err,
        ...probs.map((p) => h("p.note.err", { role: "alert" }, problemWords(p.code))));
    }

    // What Immich knows about an item: people, places, days, cameras, albums.
    function moreFields(rule, fieldProbs) {
      const w = rule.when;
      const set = [w.people.length ? "people" : "", w.places.length ? "places" : "", w.taken_from || w.taken_to ? "days" : "", w.cameras.length ? "cameras" : "", w.in_no_album ? "albums" : ""].filter(Boolean);
      const bad = RE.problems.some((p) => p.rule === RE.sel && ["people", "places", "cameras", "taken"].includes(p.field));
      const home = w.people.length ? w.server : instanceId();
      const url = immichUrl(home);
      const away = w.people.length > 0 && home !== instanceId();
      const name = (j) => `person ${j + 1}`;
      const day = (key, label) => h("label.f", { for: `re-${key}` }, label,
        h("input.in", { id: `re-${key}`, type: "date", value: w[key] || "", onchange: (e) => { if (e.target.value) w[key] = e.target.value; else delete w[key]; touch(); paintList(); } }));
      const short100 = (code) => (v) => (v.length > 100 ? code : null);
      return h("details.fold", { "data-fold": "rule-more", open: RE.more ?? (set.length > 0 || bad), ontoggle: (e) => { if (e.target.isConnected) RE.more = e.target.open; } },
        h("summary", `More conditions${set.length ? `: ${set.join(", ")}` : ""}`),
        h("div.stack",
          h("p.note", "All of these must hold too. Siftar asks Immich for them each time the rules run, and doesn't keep the answers."),
          chipField(rule, "people", "And it shows one of these people", away
            ? `These people are on ${home}. Choose that server above to add more.`
            : `Open the person in Immich and copy the address of their page. The rule then works only on ${home}. It never matches photos of someone who was under 18 at the time, if Immich has their birthday.`, {
            placeholder: "Address of the person in Immich", off: away || !home, max: 2000,
            read: (v) => { const m = v.toLowerCase().match(/(?:^|\/people\/)([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})(?=$|[/?#])/); return m ? m[1] : ""; },
            check: (v) => (v ? null : "person_link"),
            added: () => { w.server = home; },
            name,
            show: (t, j) => (url ? h("a", { href: `${url}/people/${t}`, target: "_blank", rel: "noreferrer" }, cap(name(j))) : cap(name(j))),
          }),
          chipField(rule, "places", "And it was taken in one of these places", "A city, state or country, spelled as Immich shows it. Add the country if a name is used twice: Paris, France.",
            { placeholder: "Add a place, like Lisbon", check: short100("place_name") }),
          h("div.g2", day("taken_from", "Taken from this day"), day("taken_to", "Until this day")),
          ...fieldProbs("taken"),
          chipField(rule, "cameras", "And with one of these cameras", "The make, the model or both, spelled as Immich shows it.",
            { placeholder: "Add a camera, like Canon EOS R5", check: short100("camera_name") }),
          switchBox("re-noalbum", !!w.in_no_album, "Only if it is in none of my albums", (v) => { if (v) w.in_no_album = true; else delete w.in_no_album; touch(); paint(); }),
          h("p.note", "Albums others share with you count as yours. Siftar's own don't. If your phone adds photos to albums a while after the upload, a rule on new uploads can be too early.")));
    }

    function selectField(id, label, value, options, onchange, disabled) {
      const sel = h("select.in", { id, disabled, onchange: (e) => onchange(e.target.value) },
        ...options.map(([v, t]) => h("option", { value: v, selected: String(value ?? "") === v }, t)));
      return h("label.f", { for: id }, label, sel);
    }

    function editor() {
      const rule = RE.rules[RE.sel];
      if (!rule) {
        return h("section.card.line", h("h2", "Rule editor"), h("p.say", "Add a rule to start."));
      }
      const probs = RE.problems.filter((p) => p.rule === RE.sel);
      const fieldProbs = (f) => probs.filter((p) => p.field === f).map((p) => h("p.note.err", { role: "alert" }, problemWords(p.code)));
      const t = rule.then;
      const trashOn = !!t.trash;
      const trashLocked = !allowTrash && !(trashOn && wasTrash.has(rule.title));
      const title = h("input.in", { id: "re-title", type: "text", maxlength: 64, autocomplete: "off", value: rule.title });
      title.addEventListener("input", () => { rule.title = title.value; touch(); });
      // Only the list repaints here, so a click into the next field isn't lost.
      title.addEventListener("change", () => paintList());
      const setThen = (k, v) => { if (v === "" || v === undefined) delete t[k]; else t[k] = v; touch(); paint(); };
      const del = btn("Delete rule", { kind: "x", icon: "trash" });
      del.addEventListener("click", async () => {
        const yes = await confirmDialog({ title: `Delete ${rule.title || "this rule"}?`, body: "It goes when you save. Until then, Discard changes brings it back.", ok: "Delete", danger: true });
        if (!yes) return;
        RE.rules.splice(RE.sel, 1);
        RE.sel = Math.max(0, RE.sel - 1);
        touch();
        paint();
      });

      const thenBlk = h("div.blk",
        h("b.lead", "Then"),
        h("label.f", { for: "re-album" }, "Add to a Siftar album (leave empty for none)",
          h("input.in", { id: "re-album", type: "text", maxlength: 64, autocomplete: "off", value: t.album || "", disabled: trashOn,
            oninput: (e) => { if (e.target.value.trim()) t.album = e.target.value.trim(); else delete t.album; touch(); } })),
        h("p.note", `An album Siftar makes and owns, named \u201c${r.album_prefix || "Siftar: "}\u2026\u201d. Albums you made are never touched.`),
        ...fieldProbs("album"),
        h("div.g3",
          selectField("re-archive", "Archive", t.archive === undefined ? "" : t.archive ? "1" : "0",
            [["", "Leave as is"], ["1", "Archive"], ["0", "Back to the timeline"]],
            (v) => setThen("archive", v === "" ? undefined : v === "1"), trashOn),
          selectField("re-fav", "Favourite", t.favorite === undefined ? "" : t.favorite ? "1" : "0",
            [["", "Leave as is"], ["1", "Mark favourite"], ["0", "Not favourite"]],
            (v) => setThen("favorite", v === "" ? undefined : v === "1"), trashOn),
          selectField("re-rating", "Rating", t.rating ?? "",
            [["", "Leave as is"], ...[0, 1, 2, 3, 4, 5].map((n) => [String(n), n ? `${n} star${n > 1 ? "s" : ""}` : "No stars"])],
            (v) => setThen("rating", v === "" ? undefined : Number(v)), trashOn)),
        ...fieldProbs("rating"),
        switchBox("re-stack", !!t.stack, `Stack items taken within ${num(RE.stackS)} seconds of each other`, (v) => setThen("stack", v || undefined), trashOn),
        h("div.gate",
          switchBox("re-trash", trashOn, "Move to Immich's trash instead", (v) => {
            if (v) { for (const k of Object.keys(t)) delete t[k]; t.trash = true; } else delete t.trash;
            touch(); paint();
          }, trashLocked && !trashOn),
          pill("Extra gate", "warn")),
        h("p.note", trashLocked
          ? "Trash rules are turned off in Siftar's settings (allow_trash), so they can't be added here."
          : "Never a hard delete, and favourites are never trashed. At most a set number of items per run, and you type the server's name before it runs for real. A trash rule does nothing else."),
        ...fieldProbs("then"));

      return h("section.card.line.ed",
        h("div.head", h("h2", "Rule editor"), h("div.end", del)),
        h("label.f", { for: "re-title" }, "Name", title),
        ...fieldProbs("title"),
        switchBox("re-on", rule.enabled, "This rule is on", (v) => { rule.enabled = v; touch(); paint(); }),
        chipField(rule, "any", "When an item has any of these Siftar tags"),
        chipField(rule, "all", "And all of these"),
        chipField(rule, "none", "But none of these"),
        selectField("re-type", "Only for", rule.when.type || "", [["", "Photos and videos"], ["image", "Photos only"], ["video", "Videos only"]],
          (v) => { if (v) rule.when.type = v; else delete rule.when.type; touch(); paint(); }),
        ...fieldProbs("type"),
        rule.when.type === "image" ? null : selectField("re-share", "On videos, the tags must show in", rule.when.share ? String(rule.when.share) : "",
          shareOptions(rule.when.share),
          (v) => { if (v) rule.when.share = Number(v); else delete rule.when.share; touch(); paint(); }),
        rule.when.type === "image" || !rule.when.share ? null
          : h("p.note", "Photos ignore this. Videos tagged before this update match only after the next tag run, which works out how much of each video a tag shows in."),
        ...fieldProbs("share"),
        moreFields(rule, fieldProbs),
        thenBlk,
        ...probs.filter((p) => !p.field).map((p) => h("p.note.err", { role: "alert" }, problemWords(p.code))),
        lastDry ? h("div.card.mini", h("b", "Last dry run: "), lastDry.state === "done"
          ? `${num(lastDry.counts.assets_changed || 0)} items would change, ${num(lastDry.counts.assets_unchanged || 0)} stay as they are.`
          : "not finished yet.", " ", h("a", { href: `#/plan/${lastDry.id}` }, "Open")) : null,
        h("p.note", "A rule always needs at least one of Siftar's own tags. Rules never use file names."));
    }

    function savesCard() {
      const list = r.saves || [];
      if (!list.length) return null;
      const s2 = h("div.slot");
      const rows = list.map((x) => {
        let cell;
        if (x.undone_by) cell = pill("Undone", null);
        else if (x.can_undo) {
          const u = btn("Undo", { kind: "g", icon: "undo" });
          u.addEventListener("click", () => act(u, s2, async () => {
            const yes = await confirmDialog({
              title: "Put back the rules from before this save?",
              body: [
                `The rules file goes back to how it was, with ${num(x.rules_before)} ${x.rules_before === 1 ? "rule" : "rules"}. Nothing changes in Immich.`,
                "If these rules were already written for real, undo that job in History too.",
              ],
              ok: "Undo this save",
            });
            if (!yes) return;
            await api(`rules/saves/${x.id}/undo`, {});
            RE.dirty = false;
            RE.rules = null;
            await render(false);
          }));
          cell = u;
        } else cell = h("span.muted", "\u2013");
        return h("tr",
          h("td", when(x.at)),
          h("td", x.kind === "undo" ? "Undo of a save" : "Saved from this page"),
          h("td.n", `${num(x.rules_before)} \u2192 ${num(x.rules_after)} rules`),
          h("td", x.job ? h("a", { href: `#/plan/${x.job}` }, `Dry run #${x.job}`) : h("span.muted", "\u2013")),
          h("td.r", cell));
      });
      return h("section.card",
        h("h2", "Recent saves"),
        h("div.scroll", h("table",
          h("thead", h("tr", h("th", "When"), h("th", "What"), h("th", "Rules"), h("th", "Dry run"), h("th.r", "Undo"))),
          h("tbody", ...rows))),
        s2,
        h("p.note", "Each save keeps the file it replaced. Undo works while the file is still the one that save wrote."));
    }

    // Album clean-ups: rename, merge and adopt, and Immich's duplicates.
    function albumsCard() {
      const card2 = h("section.card", h("h2", "Album clean-ups"));
      const probsFor = (i, f) => RE.problems.filter((p) => p.album === i && (f === undefined || p.field === f))
        .map((p) => h("p.note.err", { role: "alert" }, problemWords(p.code)));
      const text = (id, label, value, set, hint) => h("label.f", { for: id }, label,
        h("input.in", { id, type: "text", maxlength: 200, autocomplete: "off", spellcheck: "false", value: value || "", oninput: (e) => { set(e.target.value); touch(); } }),
        hint ? h("span.note", hint) : null);
      const allowBox = (a, i, words2) => h("div.gate",
        switchBox(`al-allow-${i}`, !!a.allow, words2, (v) => { a.allow = v; touch(); paint(); }),
        pill("Extra gate", "warn"));
      const list = h("div.stack");
      RE.albums.forEach((a, i) => {
        const kind = a.rename !== undefined ? "rename" : a.merge !== undefined ? "merge" : "adopt";
        const bad = RE.problems.some((p) => p.album === i);
        const del = btn("Remove", { kind: "x", icon: "trash", onclick: () => { RE.albums.splice(i, 1); touch(); paint(); } });
        const head2 = h("div.head",
          h("b", kind === "rename" ? "Rename a Siftar album" : kind === "merge" ? "Merge Siftar albums" : "Let Siftar manage one of your albums"),
          bad ? h("span.pill.err", icon("alert"), h("span", "Needs fixing")) : null,
          a.enabled ? null : h("span.pill", "Off"),
          h("div.end", switchBox(`al-on-${i}`, a.enabled, h("span.vh", "On"), (v) => { a.enabled = v; touch(); paint(); }), del));
        let fields;
        if (kind === "rename") {
          fields = [h("div.g2",
            text(`al-from-${i}`, "Album now called", a.rename, (v) => { a.rename = v; }),
            text(`al-to-${i}`, "New name", a.to, (v) => { a.to = v; })),
          h("p.note", "Only albums Siftar made. Rules that still use the old name follow the album to its new one.")];
        } else if (kind === "merge") {
          fields = [h("div.g2",
            text(`al-merge-${i}`, "Albums to merge (commas between names)", (a.merge || []).join(", "), (v) => { a.merge = v.split(","); }),
            text(`al-into-${i}`, "Into the album", a.into, (v) => { a.into = v; })),
          allowBox(a, i, "I understand items move out of the old albums"),
          h("p.note", "Only Siftar's albums, or ones you handed to Siftar. Every item moves, also ones you put there. The old albums stay, empty: Siftar never deletes an album. Undo in History puts every item back.")];
        } else {
          fields = [h("div.g2",
            text(`al-adopt-${i}`, "Your album's link in Immich", a.adopt, (v) => { a.adopt = v; }, "Open the album in Immich and copy the address."),
            text(`al-name-${i}`, "Name to use for it in rules", a.name, (v) => { a.name = v; })),
          allowBox(a, i, "I understand Siftar may add and remove items in this album"),
          h("p.note", "Siftar keeps only the album's id, never reads its name, and never renames it. It only takes out items that Siftar put in. Undo in History hands the album back.")];
        }
        add(list, [h("div.card.mini", head2, ...fields, ...probsFor(i))]);
      });
      const addEntry = (entry) => { RE.albums.push({ enabled: true, ...entry }); touch(); paint(); };
      add(card2, [
        RE.albums.length ? list : h("p.note", "No album clean-ups yet."),
        h("div.head",
          btn("Rename an album", { kind: "o", icon: "plus", onclick: () => addEntry({ rename: "", to: "" }) }),
          btn("Merge albums", { kind: "o", icon: "plus", onclick: () => addEntry({ merge: [], into: "", allow: false }) }),
          btn("Use one of my albums", { kind: "o", icon: "plus", onclick: () => addEntry({ adopt: "", name: "", allow: false }) })),
      ]);
      const mode = RE.dups === null ? "" : RE.dups.stack ? "stack" : "album";
      const dupProbs = RE.problems.filter((p) => p.field === "duplicates").map((p) => h("p.note.err", { role: "alert" }, problemWords(p.code)));
      add(card2, [
        h("h3", "Duplicates Immich found"),
        selectField("al-dups", "Group them", mode, [["", "Leave them as they are"], ["stack", "Stack each group"], ["album", "Put them in a Siftar album"]],
          (v) => { RE.dups = v === "" ? null : v === "stack" ? { stack: true } : { album: (RE.dups && RE.dups.album) || "Possible duplicates" }; touch(); paint(); }),
        mode === "album" ? text("al-dup-album", "Album name", RE.dups.album, (v) => { RE.dups.album = v.trim(); }) : null,
        ...dupProbs,
        h("p.note", "Uses the duplicates Immich's own duplicate finder lists. Siftar never deletes or trashes a copy and never picks which one to keep: you decide that in Immich. When you sort out a group there, Siftar takes it back out of its album."),
      ]);
      return card2;
    }

    const listSlot = h("div");
    function paintList() {
      listSlot.replaceChildren(rulesCard());
    }

    function paint() {
      const kids = [];
      if (serverChanged) kids.push(h("div.error", { role: "alert" }, icon("alert"), h("span", ERRORS.rules_changed_on_disk)));
      if (r.invalid) kids.push(h("div.error", { role: "alert" }, icon("alert"), h("span", "The rules file has a mistake in it, so it can't be shown. Undo the last save below, or build the rules again here and save.")));
      if (!vocab.present) kids.push(h("p.note", "There is no tag mapping file yet, so there are no tags to suggest."));
      kids.push(h("p.say", RE.dirty
        ? "You have changes that aren't saved yet. Save runs a dry run straight after, so you see what would change first."
        : "Rules say what to do with items that have certain Siftar tags, and people, places or dates if you like: adding them to an album or archiving them."));
      kids.push(h("div.rules-g", listSlot, editor()));
      paintList();
      const here = (S.status.instances || []).find((i) => i.id === instanceId());
      if (here && here.autorules) kids.push(autorulesCard(here));
      kids.push(albumsCard());
      if (dups) kids.push(window.SiftarDups.card(dups, r.duplicates && r.duplicates.enabled !== false ? r.duplicates : null));
      if (RE.rules.some((x) => x.then.trash)) {
        kids.push(h("p.note", allowTrash
          ? "Trash rules are on. Items go to Immich's trash, never deleted outright, favourites are never trashed, and you type the server's name before each run."
          : "Trash rules are off, so a rule that moves items to the trash only counts them. Turn on allow_trash in the rules part of Siftar's settings to use them."));
      }
      const sc = savesCard();
      if (sc) kids.push(sc);
      kids.push(h("datalist", { id: listId }, ...vocab.tags.map((t) => h("option", { value: t }))));
      body.replaceChildren(...kids);
    }

    paint();
    return [headBar("Rules", RE.dirty ? pill("Not saved", "warn") : null, discard, dry, save), slot, body];
  };

  // -------------------------------------------------------- your own tags
  //
  // Tags taught by example. The operator names one of their Immich tags or
  // albums as examples and the tag Siftar should add. Siftar learns from
  // Immich's own picture model and shows, as counts, how it did on items it
  // didn't learn from. A version is switched on here; the tags themselves
  // are written by an ordinary tag job (dry run first). Counts only.

  const LT = { pick: {} };

  const CHECK_WORDS = {
    not_found: "Siftar couldn't find that in Immich. Check the spelling (it must match exactly, including capitals).",
    ambiguous: "More than one album has that name. Rename one in Immich, or use a tag.",
    too_few: "Siftar needs at least 20 photos as examples.",
  };

  const pctOf = (a, b) => (b ? `${Math.round((100 * a) / b)}%` : "–");

  function learnedNewDialog(data) {
    return new Promise((resolve) => {
      const names = Object.keys(data.servers);
      const inst = h("select.in", { id: "lt-inst" }, ...names.map((n) => h("option", { value: n, selected: n === instanceId() }, n)));
      const name = h("input.in", { id: "lt-name", type: "text", maxlength: 64, autocomplete: "off", "aria-describedby": "lt-name-note" });
      const kind = h("select.in", { id: "lt-kind" },
        h("option", { value: "tag" }, "One of my Immich tags"),
        h("option", { value: "album" }, "One of my Immich albums"));
      const source = h("input.in", { id: "lt-src", type: "text", maxlength: 200, autocomplete: "off", spellcheck: "false", "aria-describedby": "lt-src-note" });
      const words = h("input.in", { id: "lt-words", type: "text", maxlength: data.phrase_max, autocomplete: "off", "aria-describedby": "lt-words-note" });
      const srcNote = h("p.note", { id: "lt-src-note" });
      const srcLabel = h("span", "Tag");
      const sayKind = () => {
        srcLabel.textContent = kind.value === "tag" ? "Tag" : "Album";
        srcNote.textContent = kind.value === "tag"
          ? "Type the tag exactly as Immich shows it, with its parents, like Hobbies/Kites."
          : "Type the album's name exactly as Immich shows it.";
      };
      kind.addEventListener("change", sayKind);
      sayKind();
      const slot = h("div.slot");
      const d = h("dialog.wide", { "aria-labelledby": "lt-t" });
      const close = (v) => { d.close(); d.remove(); resolve(v); };
      const go = btn("Check examples", { icon: "search" });
      go.addEventListener("click", () => act(go, slot, async () => {
        const r = await api("learned", { instance: inst.value, name: name.value, kind: kind.value, source: source.value, phrase: words.value.trim() || null });
        close(r.id);
      }));
      add(d, [
        h("h2", { id: "lt-t" }, "Teach Siftar a tag"),
        h("p.say", "Pick photos you have already tagged or put in an album. Siftar learns what they have in common and finds others like them."),
        names.length > 1 ? h("label.f", { for: "lt-inst" }, "Immich server", inst) : null,
        h("label.f", { for: "lt-name" }, "Name of the new tag", name),
        h("p.note", { id: "lt-name-note" }, `Siftar adds it as ${data.parent}/${data.family}/<name>. It never changes your own tags or albums.`),
        h("label.f", { for: "lt-kind" }, "Examples", kind),
        h("label.f", { for: "lt-src" }, srcLabel, source),
        srcNote,
        h("label.f", { for: "lt-words" }, "Describe it in words (optional)", words),
        h("p.note", { id: "lt-words-note" }, `Like “a red kite flying over a beach”. The words only help Siftar’s first guess. It still needs at least ${data.min_examples} examples before you can switch the tag on.`),
        slot,
        h("div.end", btn("Cancel", { kind: "g", onclick: () => close(null) }), go),
      ]);
      d.addEventListener("cancel", (e) => { e.preventDefault(); close(null); });
      document.body.appendChild(d);
      d.showModal();
      name.focus();
    });
  }

  function learnedWordsDialog(t, data) {
    return new Promise((resolve) => {
      const words = h("input.in", { id: "lw-words", type: "text", maxlength: data.phrase_max, autocomplete: "off", value: t.phrase || "", "aria-describedby": "lw-note" });
      const slot = h("div.slot");
      const d = h("dialog", { "aria-labelledby": "lw-t" });
      const close = (v) => { d.close(); d.remove(); resolve(v); };
      const go = btn("Save words");
      go.addEventListener("click", () => act(go, slot, async () => {
        const r = await api(`learned/${t.id}/phrase`, { phrase: words.value.trim() || null });
        close(r);
      }));
      add(d, [
        h("h2", { id: "lw-t" }, `Words for ${t.name}`),
        h("label.f", { for: "lw-words" }, "Describe it in words", words),
        h("p.note", { id: "lw-note" }, t.versions.length
          ? "Siftar learns again with the new words. That makes a new version: what is on now stays on until you switch the new one on and look at a dry run. Leave it empty to learn from examples only."
          : "Siftar uses them the first time it learns. Leave it empty to learn from examples only."),
        slot,
        h("div.end", btn("Cancel", { kind: "g", onclick: () => close(null) }), go),
      ]);
      d.addEventListener("cancel", (e) => { e.preventDefault(); close(null); });
      document.body.appendChild(d);
      d.showModal();
      words.focus();
    });
  }

  function learnedVersion(t, v, slot) {
    const steps = v.curve.steps;
    const at = LT.pick[t.id] ?? v.threshold;
    let i = Math.max(0, steps.findIndex((s) => Math.abs(s.at - at) < 1e-9));
    const sum = h("div");
    const others = Math.max(0, t.library_items - v.examples);
    const paint = () => {
      const s = steps[i];
      const ex = s.found + s.missed;
      const oth = v.others;
      // The others were a sample: scale its wrong picks to the whole library.
      const guess = oth ? Math.round((s.wrong / oth) * Math.max(others, oth)) : 0;
      const right = s.found ? s.found / (s.found + (s.wrong / Math.max(oth, 1)) * Math.max(others, oth)) : 0;
      const ws = v.curve.words ? v.curve.words[i] : null;
      const wRight = ws && ws.found ? ws.found / (ws.found + (ws.wrong / Math.max(oth, 1)) * Math.max(others, oth)) : 0;
      sum.replaceChildren(...[
        h("div.g4",
          stat("Found", s.found, `of ${num(ex)} held-back examples`),
          stat("Missed", s.missed, `${pctOf(s.missed, ex)} of them`),
          stat("Wrongly picked", s.wrong, `of ${num(oth)} other items tested`),
          h("div.card.stat", h("i", "When it says yes"), h("b", `${Math.round(100 * right)}%`), h("span.note", "it's right about this often, across your library"))),
        h("p.note", `Tested on items it didn't learn from. At this strictness, about ${num(guess)} of your other ${num(others)} items may get the tag too.`),
        ws ? h("p.note", `Your words alone, at the same strictness, would have found ${num(ws.found)} of ${num(ex)} and been right ${Math.round(100 * wRight)}% of the time. This version starts from them and learns from your examples.`) : null].filter(Boolean));
    };
    const range = h("input", {
      id: `lt-r-${t.id}`, type: "range", min: 0, max: steps.length - 1, step: 1, value: i,
      "aria-valuetext": `Strictness ${steps[i].at}`,
    });
    const use = btn("Use this strictness", { kind: "o" });
    const sync = () => { use.disabled = Math.abs(steps[i].at - v.threshold) < 1e-9; };
    range.addEventListener("input", () => {
      i = Number(range.value);
      LT.pick[t.id] = steps[i].at;
      range.setAttribute("aria-valuetext", `Strictness ${steps[i].at}`);
      paint(); sync();
    });
    use.addEventListener("click", () => act(use, slot, async () => {
      await api(`learned/${t.id}/threshold`, { at: steps[i].at });
      delete LT.pick[t.id];
      render(true);
    }));
    paint(); sync();
    return [
      sum,
      v.curve.meets_target ? null : checkLine("warn", "Not very sure yet",
        "Even at its strictest, it is wrong more than one time in ten. More examples usually help: add photos to the tag or album, then learn again."),
      h("label.f", { for: range.id }, "Strictness: looser finds more, stricter makes fewer mistakes", range),
      h("div.end", use),
    ];
  }

  // Why the last round of yes or no ended without its pictures.
  const ASK_ENDED = {
    stopped: "The last time, getting the pictures was stopped.",
    failed: "The last time, Siftar couldn't get the pictures. Its job says more: look in Jobs.",
    models_changed: "The last round was ended because a model was switched. Your answers still count.",
    no_safety_model: "This needs an active model with the child-safety labels, so that nothing unsafe is ever shown here. Switch one on in Models and score your pictures with it, then try again.",
    nothing_to_ask: "There is nothing left to ask about: every picture that may be shown was answered, or isn't scored yet.",
    pictures_no_folder: "Siftar found no memory folder for the pictures. The Accuracy page says what to add.",
    pictures_not_ram: "The folder for the pictures is on a disk, not in memory. The Accuracy page says what to add.",
  };
  const WAITS = "The next real tag run then needs a new dry run. Tag new uploads and Sort new uploads stop until you approve it.";

  // Yes or no about the pictures a tag is least sure of, and learning from it.
  function teachPart(t, data, running, learnNow, slot) {
    const a = t.teach;
    const o = a.open;
    const fresh = a.new_yes + a.new_no;
    const out = [h("h3.second", "Answer yes or no")];
    if (o) {
      const say = o.state === "ready"
        ? (o.list_unread ? "No picture is shown until Siftar has read your Leave alone list. That takes a moment after you change it." : `${num(o.answered)} of ${num(o.total)} answered.`)
        : o.job_state === "paused" ? "This is waiting: its job is paused. Look in Jobs to see why."
          : o.job_state === "pending" ? "Waiting for Siftar's worker to start." : "Getting the pictures ready.";
      const stop = btn(o.state === "ready" ? "End this round" : "Stop", { kind: "g" });
      stop.addEventListener("click", () => act(stop, slot, async () => {
        await api(o.state === "ready" ? `teach/rounds/${o.id}/end` : `jobs/${o.job}/stop`, {});
        render(true);
      }));
      out.push(h("p.say", say), h("div.gate",
        o.state === "ready" ? (o.list_unread ? null : h("a.btn", { href: `#/teach/${o.id}` }, o.answered ? "Carry on" : "Start answering"))
          : h("a.btn.o", { href: `#/plan/${o.job}` }, `Job #${o.job}`), stop));
    } else {
      const ask = btn(`Get ${num(data.ask)} pictures to answer`, { kind: "o", icon: "target", disabled: running || Boolean(data.pictures) });
      ask.addEventListener("click", () => act(ask, slot, async () => { await api(`learned/${t.id}/ask`, {}); render(true); }));
      out.push(h("p.say", "Siftar shows you the pictures it is least sure about. Your answers become examples for the next version."));
      if (data.pictures) out.push(checkLine("warn", "One thing to add first", ASK_ENDED[data.pictures]));
      else if (ASK_ENDED[a.last_code]) out.push(h("p.note", ASK_ENDED[a.last_code]));
      out.push(h("div.gate", ask));
    }
    if (fresh) {
      const learn = btn("Learn from them", { icon: "spark", kind: o ? "o" : undefined, disabled: running || Boolean(o && o.state !== "ready") });
      learn.addEventListener("click", () => learnNow(learn));
      out.push(h("div.wait.airq", h("div.t", h("b", `${num(fresh)} new ${fresh === 1 ? "answer" : "answers"}: ${num(a.new_yes)} yes, ${num(a.new_no)} no`),
        h("span", `Learning makes a new version. Nothing changes until you switch it on. ${WAITS}`)), learn));
    }
    if (a.answers && !(o && o.state !== "ready")) {
      const forget = btn("Forget these answers…", { kind: "g", icon: "trash", disabled: running });
      forget.addEventListener("click", () => act(forget, slot, async () => {
        const yes = await confirmDialog({
          title: `Forget your answers about ${t.name}?`, danger: true, ok: "Forget them",
          body: `Siftar deletes ${num(a.answers)} ${a.answers === 1 ? "answer" : "answers"}. Versions that learned from them stay as they are. This can't be undone.`,
        });
        if (yes) { await api(`learned/${t.id}/forget`, {}); render(true); }
      }));
      out.push(h("div.gate", forget));
    }
    return out;
  }

  // How a version does at its own strictness, on items it didn't learn from.
  function versionFigures(t, v) {
    const s = v.curve.steps.find((x) => Math.abs(x.at - v.threshold) < 1e-9) || v.curve.steps[0];
    const others = Math.max(0, t.library_items - v.examples);
    const wrong = (s.wrong / Math.max(v.others, 1)) * Math.max(others, v.others);
    return { found: s.found, of: s.found + s.missed, right: s.found ? s.found / (s.found + wrong) : 0 };
  }

  // A newer version than the one that is on: how they compare, and the switch.
  function newerVersion(t, now, next, slot) {
    const row = (v, label) => {
      const f = versionFigures(t, v);
      return h("tr", h("td", h("b", `Version ${v.version}`), h("div.note", label)),
        h("td.n", `${num(f.found)} of ${num(f.of)}`), h("td.n", `${Math.round(100 * f.right)}%`));
    };
    const go = btn(`Switch to version ${next.version}…`, { icon: "play", disabled: !next.current_clip });
    go.addEventListener("click", () => act(go, slot, async () => {
      const yes = await confirmDialog({
        title: `Switch ${t.name} to version ${next.version}?`, ok: `Switch to version ${next.version}`,
        body: [WAITS, "You can switch back in History and undo."],
      });
      if (yes) { await api(`learned/${t.id}/switch`, { version: next.version }); render(true); }
    }));
    return [h("h3.second", `There is a newer version: ${next.version}`),
      h("div.scroll", h("table",
        h("thead", h("tr", h("th", "Version"), h("th", "Examples found"), h("th", "Right when it says yes"))),
        h("tbody", row(now, "In use"), row(next, "New")))),
      h("div.wait.airq", h("div.t", h("span", WAITS)), go)];
  }

  function learnedCard(t, data) {
    const slot = h("div.slot");
    const on = t.active_version !== null;
    const job = t.job;
    const running = job && ["pending", "running"].includes(job.state);
    const latest = t.versions[t.versions.length - 1];
    const shown = (on ? t.versions.find((v) => v.version === t.active_version) : latest) || null;
    const ml = data.servers[t.instance]?.ml;
    const piled = t.source.kind === "pile";
    const src = piled ? "a pile of look-alike photos" : `${t.source.kind === "tag" ? "Tag" : "Album"} “${t.source.name}”`;
    let state;
    if (on) state = pill(`On, version ${t.active_version}`, "ok");
    else if (t.check.state === "failed") state = pill("Examples not found", "err");
    else if (["pending", "running"].includes(t.check.state)) state = pill("Checking examples");
    else if (running) state = pill("Learning", "p");
    else if (latest) state = pill("Learned, off");
    else state = pill("Not learned yet");

    const lines = [];
    lines.push(t.phrase
      ? h("p.say", `Words: “${t.phrase}”.`)
      : h("p.note", `No words yet. Words only help Siftar’s first guess; it still needs at least ${data.min_examples} examples.`));
    if (t.check.state === "passed") lines.push(h("p.say", `Examples: ${src}, ${num(t.check.items)} photos.`));
    else if (t.check.state === "failed") lines.push(checkLine("err", `Examples: ${src}`, CHECK_WORDS[t.check.code] || "Siftar couldn't reach Immich to look. Check again in a moment."));
    else lines.push(h("p.say", `Examples: ${src}. Siftar is looking for them in Immich…`));
    if (t.phrase && t.check.state === "failed" && t.check.code !== "ambiguous") {
      lines.push(h("p.note", "To find examples, search Immich with these words (smart search), tag the photos that fit, then use that tag here."));
    }
    if (data.servers[t.instance] && !data.servers[t.instance].safety_model) {
      lines.push(checkLine("warn", "Needs a model with the child-safety labels",
        "Siftar adds your own tags only to photos such a model has checked. Switch one on in Models (the drawing and 3D tagger from the catalogue has them) and use it in your tag mapping."));
    }
    if (!ml) lines.push(checkLine("warn", "Needs Immich's machine-learning address", "Add it in Settings > Immich servers, so Siftar can use Immich's picture model."));
    if (running) {
      const c = job.counts || {};
      const read = (c.embeddings_fetched || 0) + (c.embeddings_reused || 0);
      lines.push(h("p.say", statePill(job.state, job.reason), ` ${num(read)} items read, ${num(c.items_scored || 0)} scored.`));
    } else if (job && job.state === "failed") {
      lines.push(checkLine("err", "The last run didn't finish",
        (job.counts || {}).examples !== undefined ? `Only ${num(job.counts.examples)} examples could be used. Siftar needs at least ${data.min_examples}. Run a library check if you added photos recently.` : "See the Jobs page for what happened."));
    }

    const acts = [];
    const learn = btn(latest ? "Learn again" : "Learn", { icon: "spark", disabled: running || !ml || t.check.state !== "passed" });
    const learnNow = (b) => act(b, slot, async () => { await api(`learned/${t.id}/learn`, {}); render(true); });
    learn.addEventListener("click", () => learnNow(learn));
    acts.push(learn);
    const wordsBtn = btn(t.phrase ? "Change words…" : "Add words…", { kind: "g", disabled: running });
    wordsBtn.addEventListener("click", () => act(wordsBtn, slot, async () => { if (await learnedWordsDialog(t, data)) render(true); }));
    acts.push(wordsBtn);
    if (t.check.state !== "passed" && !["pending", "running"].includes(t.check.state)) {
      const again = btn("Check again", { kind: "g", icon: "refresh" });
      again.addEventListener("click", () => act(again, slot, async () => { await api(`learned/${t.id}/check`, {}); render(true); }));
      acts.push(again);
    }
    if (shown) {
      if (on) {
        const off = btn("Switch off…", { kind: "g" });
        off.addEventListener("click", () => act(off, slot, async () => {
          const yes = await confirmDialog({
            title: `Switch off ${t.name}?`,
            body: ["The next tag run removes this tag from the items Siftar put it on. Nothing else changes.", "You can switch it on again at any time."],
            ok: "Switch off",
          });
          if (yes) { await api(`learned/${t.id}/switch`, { version: null }); render(true); }
        }));
        const find = btn("Find new matches", { kind: "g", icon: "search", disabled: running || !ml });
        find.addEventListener("click", () => act(find, slot, async () => { await api(`learned/${t.id}/score`, {}); render(true); }));
        acts.push(find, off);
      } else {
        const sw = btn("Switch on…", { icon: "play", disabled: running || !shown.current_clip });
        sw.addEventListener("click", () => act(sw, slot, async () => {
          const yes = await confirmDialog({
            title: `Switch on ${t.name}, version ${shown.version}?`,
            body: [`Next, a tag dry run shows how many items would get ${data.parent}/${data.family}/${t.name}. Nothing is written until you approve it.`,
              "Tag new uploads waits until you have looked at that dry run."],
            ok: "Switch on",
          });
          if (yes) { await api(`learned/${t.id}/switch`, { version: shown.version }); render(true); }
        }));
        acts.unshift(sw);
      }
    }
    if (!on) {
      const rm = btn("Remove…", { kind: "g", icon: "trash", disabled: running });
      rm.addEventListener("click", () => act(rm, slot, async () => {
        const yes = await confirmDialog({
          title: `Remove ${t.name}?`,
          body: [`Siftar forgets what it learned for this tag${piled ? " and which photos were in its pile" : ""}. ${piled ? "Your photos are" : "Your own tag or album is"} not touched.`, "Tags it already wrote stay until a tag run or an undo takes them off."],
          ok: "Remove", danger: true,
        });
        if (yes) { await api(`learned/${t.id}/remove`, {}); render(true); }
      }));
      acts.push(rm);
    }

    const parts = [h("h2", t.name, state), h("div.act", ...acts), ...lines];
    const wide = h("div.wide");
    if (shown && !running) {
      if (on && latest.version > shown.version) add(wide, newerVersion(t, shown, latest, slot));
      const said = shown.curve.answers;
      const yn = said ? ` That includes your ${num(said.yes)} yes and ${num(said.no)} no answers. They aren't in the counts below, because they were picked for being hard.` : "";
      add(wide, [h("p.note", `Version ${shown.version} learned from ${num(shown.examples)} examples and ${num(shown.others)} other items, ${when(shown.created_at)}.${yn}`)]);
      if (!shown.current_clip) add(wide, [checkLine("warn", "Immich's picture model has changed", "Learn again so it matches.")]);
      if (shown.words_changed) add(wide, [checkLine("warn", "Your words changed since this version", "Learn again to use the new words. It makes a new version; this one stays as it is.")]);
      if (piled) add(wide, [h("p.note", `Its examples were picked by Siftar. The figures say how well it finds photos like the pile, not how well the name fits. Answer ${num(data.ask)} pictures to check that.`)]);
      add(wide, learnedVersion(t, shown, slot));
      if (on) add(wide, [h("p.note", "Changing the strictness makes a new version. The next tag run needs a new dry run, and Tag new uploads waits for it.")]);
    }
    if (shown) add(wide, teachPart(t, data, running || !ml || t.check.state !== "passed", learnNow, slot));
    add(wide, [slot]);
    parts.push(wide);
    return h("section.card.job.lt", ...parts);
  }

  SCREENS.learned = async () => {
    const data = await api("learned");
    const mine = data.learned.filter((t) => matches(t.name, t.source.name));
    const out = [head("Your own tags", btn("Teach a new tag", {
      icon: "plus", disabled: !Object.keys(data.servers).length,
      onclick: async () => { const id = await learnedNewDialog(data); if (id) render(true); },
    }))];
    out.push(h("p.say", `Show Siftar examples from one of your own Immich tags or albums, and it finds similar photos and tags them ${data.parent}/${data.family}/<name>. Your own tags and albums are only read, never changed.`));
    if (!data.learned.length) {
      out.push(card(null, h("p.say", `Nothing yet. You need at least ${data.min_examples} example photos, and a library check of the server.`)));
    }
    for (const t of mine) out.push(learnedCard(t, data));
    const missing = window.SiftarPiles.card(data);
    if (missing) out.push(missing);
    const anyOn = data.learned.some((t) => t.active_version !== null);
    if (anyOn) {
      const slot = h("div.slot");
      const dry = btn("Start a tag dry run", { icon: "flask" });
      dry.addEventListener("click", () => act(dry, slot, async () => {
        const j = await api("jobs", { kind: "tag", instance: instanceId() });
        location.hash = `#/plan/${j.job}`;
      }));
      out.push(card("Next: see what would change", h("p.say", "Your own tags are written by the usual tag job, with the same dry run, safety checks and undo as every other tag."), h("div.end", dry), slot));
    }
    out.push(h("p.note", "Siftar keeps the picture model's numbers for these photos in its own database only, to learn again quickly. The child-safety filter runs first on every item, and Siftar never makes a tag about children."));
    return out;
  };

  // The tag map has its own file, tagmap.js.
  SCREENS["tag-map"] = () => window.SiftarTagMap.screen({ h, icon, btn, api, act, confirmDialog, errorLine, progressBlock, instanceId, when, head });

  // --------------------------------------------------------------- models

  const STATUS_PILL = {
    active: ["Active", "ok"], tested: ["Tested", "p"], verified: ["Downloaded", null],
    staged: ["Downloading", null], held: ["Held", "warn"], retired: ["Earlier version", null], deleting: ["Deleting", "p"],
  };

  const pct = (pm) => `${(Number(pm || 0) / 10).toLocaleString(undefined, { maximumFractionDigits: 1 })}%`;

  const POLICY = {
    notify: "Siftar looks for new versions on its own, downloads them and tests them. You decide when to switch.",
    auto: "Siftar looks for new versions, tests them, and switches when they pass. You can always switch back.",
    off: "Siftar only looks for new versions when you press Check for updates.",
  };

  // Said before a model goes off, when no other one can check pictures.
  const lastSafety = (p) => p.last_safety
    ? h("p.say", h("b", "This is the last model in use with the child-safety labels."),
      " New pictures won't be checked by it. Your own tags and detector tags will wait until a model with these labels is on again. Items it already stopped stay stopped.")
    : null;

  // Preview, confirm, then switch back. Resolves true if it switched.
  async function switchBack(jobId) {
    const p = await api(`jobs/${jobId}/undo`, { live: false });
    const yes = await confirmDialog({
      title: `Switch ${p.name} back?`,
      body: [!p.from
        ? `${p.name} is switched on again, at version ${p.to}.`
        : p.to
        ? `${p.name} goes back to version ${p.to}, which is still on disk. Version ${p.from} stays downloaded.`
        : `${p.name} is switched off again. Version ${p.from} stays downloaded.`,
      lastSafety(p),
      "Photos keep the scores they already have from each version."].filter(Boolean),
      ok: "Switch back",
    });
    if (!yes) return false;
    await api(`jobs/${jobId}/undo`, { live: true });
    return true;
  }

  // Dry run, confirm, then switch a model off. Undo: Switch back in History.
  async function switchOff(name) {
    const p = await api("models/switch-off", { name, live: false });
    const yes = await confirmDialog({
      title: `Switch ${name} off?`,
      body: [`Siftar stops using ${name} for new scoring and tags. Version ${p.from} stays downloaded and tested, so you can switch it on again at any time.`,
        lastSafety(p),
        `${Number(p.assets_scored || 0).toLocaleString()} items keep the scores they already have from it. To undo this, use Switch back on this switch in History.`].filter(Boolean),
      ok: "Switch off",
    });
    if (!yes) return;
    await api("models/switch-off", { name, live: true });
    render(true);
  }

  const diskSize = (b) => (b >= 1e9 ? gbytes(b) : mb(b));

  // Dry run, confirm, then delete a version's files. There is no undo.
  async function deleteModel(m, others) {
    const p = await api("models/delete", { name: m.name, version: m.version, live: false });
    const yes = await confirmDialog({
      title: `Delete ${p.name} ${p.version}?`,
      body: [
        p.on ? "It is in use now, so this also switches it off." : null,
        lastSafety(p),
        `Its files are removed from your server, which frees ${diskSize(p.bytes)}.${others ? " Other versions of this model stay." : ""} ${p.can_add_again
          ? "This can't be undone, but you can download the model again under Add models."
          : "This can't be undone. It isn't one of the ready-to-use models, so to get it back you need its manifest file."}`,
        p.assets_scored
          ? `Siftar keeps what it saw in ${num(p.assets_scored)} items, so anything it stopped for child safety stays stopped.`
          : null,
        p.assets_scored
          ? "Tags already in Immich stay for now. The next tag run takes off those that came only from this model, on items another model in use has looked at."
          : null,
      ].filter(Boolean),
      ok: "Delete",
      danger: true,
    });
    if (!yes) return;
    await api("models/delete", { name: m.name, version: m.version, live: true });
    render(true);
  }

  // Preview, confirm, then put a learned tag's earlier version back.
  async function learnedBack(jobId) {
    const p = await api(`jobs/${jobId}/undo`, { live: false });
    const yes = await confirmDialog({
      title: "Switch your own tag back?",
      body: [p.to ? `It goes back to version ${p.to}.` : "It is switched off again.",
        "The next tag run needs a new dry run, as after any change."],
      ok: "Switch back",
    });
    if (!yes) return false;
    await api(`jobs/${jobId}/undo`, { live: true });
    return true;
  }

  // The button that switches a tested version on: dry run, confirm, switch.
  function switchOnButton(u, slot, look) {
    const sw = btn(u.from ? "Switch…" : "Switch on…", look);
    sw.addEventListener("click", () => act(sw, slot, async () => {
      const r = await api("models/switch", { name: u.name, version: u.to });
      const p = r.preview;
      const yes = await confirmDialog({
        title: `Switch ${u.name} to version ${u.to}?`,
        body: [
          p.from
            ? `It agreed with version ${p.from} on ${pct(p.agreement_pm)} of tags on ${num(p.compare_pictures)} test pictures (needs ${pct(p.agreement_needed_pm)}).`
            : "It passed its self-test.",
          p.assets_to_rescore
            ? `${num(p.assets_to_rescore)} photos were scored by the old version. They are scored again with the new one the next time scoring runs. Nothing changes in Immich until you tag.`
            : "Nothing changes in Immich until you tag.",
          p.from ? `Version ${p.from} stays on disk, so you can switch back at any time.` : "You can switch it off again at any time.",
          (S.status.instances || []).some((i) => i.autotag && i.autotag.on)
            ? "Tag new uploads waits after a switch: it starts again once you run a new dry run and approve it."
            : null,
        ].filter(Boolean),
        ok: "Switch now",
      });
      if (!yes) return;
      await api("models/switch", { name: u.name, version: u.to, live: true });
      render(true);
    }));
    return sw;
  }

  function updateCard(u, slot) {
    const sw = switchOnButton(u, slot, { icon: "play" });
    const keep = btn("Keep current", { kind: "g" });
    keep.addEventListener("click", () => act(keep, slot, async () => {
      await api("models/keep", { name: u.name, version: u.to });
      render(true);
    }));
    const lines = u.from
      ? [`Agreed with version ${u.from} on ${pct(u.agreement_pm)} of tags (needs ${pct(u.agreement_needed_pm)}), on ${num(u.compare_pictures)} test pictures.`,
        `${num(u.labels_added)} labels added, ${num(u.labels_removed)} removed. Every safety label is still there.`]
      : ["Passed its self-test. This is the first version of this model."];
    return h("section.card.job",
      h("h3", u.from ? `New version of ${u.name}` : `${u.name} is ready to switch on`, pill("Ready", "ok")),
      h("div.act", keep, sw),
      h("p", `Version ${u.to}`),
      ...lines.map((t) => h("p", t)),
      slot);
  }

  function heldLine(x, slot) {
    let why;
    if (x.kept_by_you) why = "You kept the current version.";
    else if (!x.self_test_passed) why = "It failed its self-test.";
    else if (x.safety_labels_lost) why = "It dropped a label the safety filter relies on.";
    else if (x.agreement_pm != null) why = `It agreed on ${pct(x.agreement_pm)} of tags, below the ${pct(x.agreement_needed_pm)} needed.`;
    else why = "It didn't pass a check.";
    let again = null;
    if (x.kept_by_you) {
      again = btn("Test again", { kind: "g" });
      again.addEventListener("click", () => act(again, slot, async () => {
        await api("models/keep", { name: x.name, version: x.version, undo: true });
        render(true);
      }));
    }
    return h("div.wait", h("span.dot.warn"), h("div.t", h("b", `${x.name} ${x.version}: not switched on`), h("span", why)), again);
  }

  const STYLE_NAMES = { photo: "Photo", drawing: "Drawing", "3d": "3D", text: "Text" };
  const styleList = (xs) => xs.map((x) => STYLE_NAMES[x] || words(x)).join(", ");
  const CAT_STATE = {
    not_added: null,
    waiting: ["Waiting for the downloader", null],
    downloading: ["Downloading", "p"],
    downloaded: ["Downloaded, testing next", "p"],
    refused: ["Download refused", "err"],
    failed: ["Download failed", "err"],
    disk_space: ["Not enough disk space", "warn"],
    converting: ["Converting on your server", "p"],
    no_converter: ["Converter not running", "warn"],
  };
  // A converted model (Hydra) goes through more steps; some read differently.
  const CONV_STATE = {
    waiting: ["Waiting for the downloader", null],
    downloading: ["Downloading the source file", "p"],
    downloaded: ["Converted, testing next", "p"],
    failed: ["Conversion didn't finish", "err"],
  };
  const CONV_OPEN = ["waiting", "downloading", "converting", "no_converter"];
  const mb = (b) => `${Math.max(1, Math.round(Number(b || 0) / 1e6)).toLocaleString()} MB`;
  // Why the fetcher couldn't finish a catalogue download (codes from catalogue.py).
  const CAT_WHY = {
    timeout: "Hugging Face took too long to answer. Check the fetcher's network and try again.",
    connect: "The fetcher couldn't reach Hugging Face. Check its network, DNS and any firewall or proxy, then try again.",
    http_5xx: "Hugging Face had a problem on its side. Try again later.",
    http_429: "Hugging Face asked Siftar to slow down. Try again in a while.",
    http_404: "Hugging Face no longer has this file. A newer Siftar may point at a new copy.",
    http_4xx: "Hugging Face refused the request. Try again later.",
    http_auth: "Hugging Face asked for a sign-in. This model may have become gated.",
    bad_response: "Hugging Face sent an answer Siftar didn't understand. Try again later.",
    host: "A download was sent to a site other than Hugging Face, so Siftar stopped.",
    scheme: "A download wasn't over HTTPS, so Siftar stopped.",
    too_many_redirects: "Hugging Face redirected too many times, so Siftar stopped.",
    too_large: "A file was bigger than its manifest says, so Siftar stopped.",
    hash: "A file didn't match its fingerprint, so Siftar threw it away. Try again; if it keeps happening, the file has changed upstream.",
    verify: "The downloaded files didn't check out against their fingerprints, so Siftar threw them away. Try again.",
    listing: "The model's file list on Hugging Face didn't match its manifest.",
    io: "The fetcher couldn't write to the models folder. Check that it exists and that Siftar's user can write to it.",
    disk_full: "The models folder ran out of space during the download.",
  };
  const CAT_WHY_ELSE = "The fetcher's log has the reason, as a code.";
  const gbytes = (b) => `${(Number(b || 0) / 1e9).toLocaleString(undefined, { maximumFractionDigits: 1 })} GB`;
  // Why a conversion didn't finish (codes from convert/service.py).
  const CONV_WHY = {
    not_set_up: "The downloader has no work folder for the converter. Update your compose file from Siftar's example (the converter service and the convert-work volume), then run docker compose up -d.",
    work_not_writable: "The downloader can't write to the converter's work folder. Remove the convert-work volume (docker volume rm siftar_convert-work) and run docker compose up -d to make it again.",
    source: "The model's file couldn't be downloaded from Hugging Face, or it didn't match its fingerprint, so Siftar threw it away. The downloader's log has the reason. Try again.",
    source_missing: "The converter couldn't see the downloaded file. Check that the converter mounts the models folder (see Siftar's example compose file), then try again.",
    memory_limit: "The converter's memory limit is too low. Set mem_limit to at least 10g for the converter in your compose file, run docker compose up -d, then try again.",
    memory: "The server didn't have enough free memory to convert safely (it needs about 9 GB for a few minutes). Try again when it's less busy, for example when no scan is running.",
    killed: "The conversion was stopped part-way, almost always because the server ran out of memory. Nothing was kept. Try again when the server is less busy.",
    interrupted: "The converter restarted while it was converting, so nothing was kept. Try again.",
    timeout: "The conversion took more than 3 hours, so Siftar stopped it. Nothing was kept.",
    check: "A check during the conversion didn't pass (the file's fingerprint or format, or the converted model didn't give the same scores), so nothing was kept.",
    crashed: "The converter stopped with an error. Its log has the reason, as a code. Try again.",
    import: "The converted files didn't check out when Siftar stored them, so it threw them away. Try again.",
    io: "The downloader couldn't write to the models folder. Check that it exists and that Siftar's user can write to it.",
  };
  const NO_CONVERTER = "The converter service isn't running, so the conversion is waiting. Start it once with docker compose up -d converter; it then waits, using little memory, until you press Add. If your compose file has no converter service, copy it and the convert-work volume from Siftar's example compose file.";

  const SAFETY_NEEDED = ["Needs a model with the child-safety labels",
    "Siftar adds this detector's tags only to items such a model has checked. Switch one on in Models (the drawing and 3D tagger from the catalogue has them) and use it in your tag mapping."];

  const SOUND_SAFETY = ["Videos where something sounds like a child get no tags",
    "On purpose: if this model hears anything that sounds like a child anywhere in a video, Siftar adds no tags from any model to that video and takes off its own. It hears videos only, and never counts as the picture model with the child-safety labels."];

  // Worst case while converting: the source, the converted files and their stored copy.
  const convDisk = (e) => Number(e.source_bytes || 0) + 2 * Number(e.bytes || 0) + 1e9;

  // What "Add" will do for a converted model, before it does it.
  function confirmConvert(e) {
    return confirmDialog({
      title: `Add ${e.title}?`,
      body: [
        `Siftar downloads the model's published file (${gbytes(e.source_bytes)}) from Hugging Face and checks it against its pinned fingerprint.`,
        "Then the converter turns it into a model Siftar can run, with Siftar's own code and no network. No code from the model's publisher is run, and the result is checked against the original's scores before anything is kept.",
        `It takes a few minutes and needs about ${gbytes(e.ram_bytes)} of free memory and ${gbytes(convDisk(e))} of free disk while it works; the download is removed afterwards. Siftar checks both first and stops with a reason if there isn't enough.`,
        "Nothing is switched on: the new model is tested, and you switch it on yourself with the usual dry run. You can cancel until it's done.",
      ],
      ok: "Download and convert",
    });
  }

  // The captioner's memory limit for a model: what it needs, and some room.
  function captionerRoom(bytes) {
    const gib = bytes / 1024 ** 3;
    return Math.ceil(gib + Math.max(3, gib * 0.15));
  }

  function confirmLarge(e) {
    return confirmDialog({
      title: `Download ${e.title}?`,
      body: [
        `It is a ${gbytes(e.bytes)} download, and needs that much disk space plus 1 GB in the models folder.`,
        `While it runs it needs about ${gbytes(e.ram_bytes)} of memory. The captioner service starts with 6 GB: set SIFTAR_CAPTIONER_MEMORY=${captionerRoom(e.ram_bytes)}g in the .env file next to your compose file, then start it again. With less, Siftar refuses to start the model and says so.`,
        "Nothing is switched on: you do that yourself, with the usual dry run.",
      ],
      ok: "Download",
    });
  }

  // Long explanations fold away behind "How it works".
  const how = (name, ...text) => h("details.fold.how", { "data-fold": `how-${name}` }, h("summary", "How it works"), ...text.filter(Boolean).map((t) => (t instanceof Node ? t : h("p.note", t))));

  function catalogueCard(entries, safetyModel) {
    const slot = h("div.slot");
    const rows = entries.map((e) => {
      let right;
      const states = e.converts ? { ...CAT_STATE, ...CONV_STATE } : CAT_STATE;
      const known = Object.prototype.hasOwnProperty.call(states, e.state);
      if (e.state === "not_added" || e.state === "refused" || e.state === "failed" || e.state === "disk_space") {
        const b = btn(e.state === "not_added" ? "Add" : "Try again", { kind: "o", icon: "plus" });
        b.addEventListener("click", () => act(b, slot, async () => {
          if (e.converts && !(await confirmConvert(e))) return;
          if (!e.converts && e.bytes > 5e9 && !(await confirmLarge(e))) return;
          await api("models/catalogue", { name: e.name });
          render(true);
        }));
        right = [known && states[e.state] ? pill(...states[e.state]) : null, b];
      } else if (e.converts && CONV_OPEN.includes(e.state)) {
        const c = btn("Cancel", { kind: "g" });
        c.addEventListener("click", () => act(c, slot, async () => {
          await api("models/catalogue/cancel", { name: e.name });
          render(true);
        }));
        right = [pill(...states[e.state]), c];
      } else if (known) {
        right = [pill(...states[e.state])];
      } else {
        const [label, kind] = STATUS_PILL[e.state] || [words(e.state), null];
        right = [pill(label, kind)];
      }
      return h("div.wait",
        h("div.t",
          h("b", e.title),
          h("span", e.summary),
          h("span.meta", e.converts
            ? `${e.name} ${e.version}, ${e.license} licence, about ${gbytes(e.bytes)} once converted, for every picture (its labels include the child-safety list). Converted once on your server.`
            : `${e.name} ${e.version}, ${e.license} licence, ${e.bytes > 5e9 ? gbytes(e.bytes) : mb(e.bytes)} to download${e.ram_bytes ? `, about ${gbytes(e.ram_bytes)} of memory while it runs` : ""}${e.hears ? ", for the sound of videos" : styleList(e.styles) ? `, for ${styleList(e.styles).replace(/, ([^,]*)$/, " and $1")}` : ""}`),
          e.state === "refused" || e.state === "failed"
            ? h("span.why.err", (e.converts && CONV_WHY[e.why]) || CAT_WHY[e.why] || CAT_WHY_ELSE) : null,
          e.state === "disk_space"
            ? h("span.why.warn", e.converts
              ? `Converting needs about ${gbytes(convDisk(e))} free in the models folder while it works (the download, the converted files and their stored copy). Free up space, then try again.`
              : `Free up at least ${mb(e.bytes)} plus 1 GB in the models folder, then try again.`) : null,
          e.state === "no_converter" ? h("span.why.warn", NO_CONVERTER) : null,
          e.state === "converting" ? h("span.why", "This takes a few minutes and about 9 GB of memory. You can leave this page; it carries on.") : null,
          e.needs_safety_model && !safetyModel ? checkLine("warn", ...SAFETY_NEEDED) : null,
          e.hears ? checkLine("warn", ...SOUND_SAFETY) : null),
        ...right.filter(Boolean));
    });
    // What you can add comes first; what you already have goes last.
    const order = entries.map((e, i) => [["active"].includes(e.state) ? 1 : 0, i]).sort((a, b) => a[0] - b[0] || a[1] - b[1]);
    return card("Ready-to-use models",
      h("p.note", "A new model is tested first. You switch it on yourself."),
      h("div.cat", ...order.map(([, i]) => rows[i])), slot,
      how("catalogue", "Each is pinned to one exact version, and every file is checked against its fingerprint after download.", "Which labels become tags is up to your tag mapping. The example mapping has a few safe-for-work rules for each model."));
  }

  function stylesCard(r) {
    const c = r.counts || {};
    const with_ml = (r.servers || []).filter((x) => x.ml);
    const slot = h("div.slot");
    const parts = [h("div.counts.n",
      ...[["photo", "Photo"], ["drawing", "Drawing"], ["3d", "3D"], ["text", "Text"], ["unknown", "Not clear"], ["not_sorted", "Not sorted yet"]]
        .map(([k, label]) => h("span", label, nb(c[k] || 0))))];
    if (!r.enabled) {
      parts.push(h("p.note", "Sorting by style is switched off in Siftar's settings, so every model runs on every item."));
    } else if (!with_ml.length) {
      parts.push(h("p.note", "To sort by style, Siftar needs your Immich server's machine-learning address (Settings > Immich servers). Until then every model runs on every item."));
    } else {
      const b = btn("Sort by style", { kind: "o", icon: "flask" });
      b.addEventListener("click", () => act(b, slot, async () => {
        const target = with_ml.find((x) => x.name === instanceId()) || with_ml[0];
        const j = await api("jobs", { kind: "route", instance: target.name });
        location.hash = `#/plan/${j.job}`;
      }));
      parts.push(h("div.end", b), slot);
    }
    parts.push(how("styles", "Immich's own picture model puts each item in a style, so scoring runs only the models made for it. Items whose style isn't clear run every model. Models that know any child-safety label always run on every item, so the child-safety filter always sees them. Counts only."));
    return card("Styles", ...parts);
  }

  function textCard(t, ms) {
    const slot = h("div.slot");
    const ready = !!t.version;
    const known = (t.servers || []).filter((x) => x.immich_ocr === true).map((x) => x.name);
    const sw = switchBox("ocr-on", t.on, "Read text in pictures", async (on) => {
      slot.replaceChildren();
      try {
        await api("text/ocr", { on });
        render(true);
      } catch (e) {
        slot.replaceChildren(errorLine(e));
      }
    }, !ready && !t.on);
    const parts = [h("div.counts.n",
      h("span", "Pictures with Siftar text", nb(t.blocks || 0)),
      h("span", "Left as you changed them", nb(t.released || 0)),
      h("span", "Stopped by the child-safety filter", nb(t.safety_held || 0))),
      h("div.end", sw)];
    if (!ready) {
      const has = ms.some((m) => m.name === t.model);
      parts.push(h("p.note", has
        ? `The text reader (${t.model}) isn't switched on yet. Switch it on in Your models once its self-test has passed.`
        : `Add the "Text reader" from Add models first. It is small (about 10 MB) and runs on the CPU.`));
    } else if (t.on) {
      const b = btn("Dry run", { kind: "o", icon: "flask" });
      b.addEventListener("click", () => act(b, slot, async () => {
        const j = await api("jobs", { kind: "ocr", instance: instanceId() });
        location.hash = `#/plan/${j.job}`;
      }));
      parts.push(h("div.end", b));
    }
    parts.push(slot);
    parts.push(h("p.note", t.all_images
      ? "Every picture is read."
      : "Only pictures sorted into the Text style are read (screenshots, signs, posters). Sort by style first."));
    if (known.length) {
      parts.push(h("p.note", `Immich itself can already search text in pictures on ${known.join(", ")}. Siftar's text is extra: it shows in each picture's description and goes with it to another server.`));
    } else {
      parts.push(h("p.note", "Newer Immich versions can search text in pictures themselves. Siftar checks each server the first time it reads, and says so here."));
    }
    parts.push(how("ocr", "Siftar adds a block marked \"Siftar: text in picture\" at the end of each description and never changes what you wrote. If you edit or delete its block, Siftar leaves that picture alone from then on. Undo takes the blocks back out. Text that names a child stops the whole picture: it gets no text and no Siftar tags. Siftar never keeps the text, and this page never shows it: counts only."));
    return card("Text in pictures", ...parts);
  }

  const CAPTIONER = {
    ready: "The captioner is running.",
    starting: "The captioner is starting the model.",
    stopped: "The captioner is idle. It starts the model when there is work.",
    failed: "The captioner couldn't start the model.",
  };
  const CAPTIONER_CODES = {
    model_unknown: "It doesn't have this model. Is ./models mounted into it?",
    model_not_verified: "The model's files don't match their fingerprints. Fetch it again.",
    no_llama_server: "Its image has no llama.cpp. Use the vulkan or rocm image for the captioner.",
    start_failed: "The model wouldn't start, on the GPU or the CPU. Check its memory limit.",
    self_test_failed: "The model failed its test on generated pictures, so it isn't used.",
    not_enough_memory: "There isn't enough memory for this model. Set SIFTAR_CAPTIONER_MEMORY (32g for Qwen4, 14g for JoyCaption) next to your compose file, check the server has that much free, then start the captioner again.",
    crashed: "The model stopped several times, so it isn't used until the next run.",
  };

  function speechCard(t, ms) {
    const slot = h("div.slot");
    const ready = !!t.version;
    const sw = switchBox("speech-on", t.on, "Write down speech in videos", async (on) => {
      slot.replaceChildren();
      try {
        await api("text/speech", { on });
        render(true);
      } catch (e) {
        slot.replaceChildren(errorLine(e));
      }
    }, !ready && !t.on);
    const nightly = switchBox("speech-nightly", t.nightly, "Every night", async (on) => {
      slot.replaceChildren();
      try {
        await api("text/speech", { nightly: on });
        render(true);
      } catch (e) {
        slot.replaceChildren(errorLine(e));
      }
    }, !t.on);
    const parts = [h("div.counts.n",
      h("span", "Videos with Siftar speech", nb(t.blocks || 0)),
      h("span", "Left as you changed them", nb(t.released || 0))),
      h("div.end", sw), h("div.end", nightly)];
    if (!ready) {
      const has = ms.some((m) => m.name === t.model);
      parts.push(h("p.note", has
        ? `The speech listener (${t.model}) isn't switched on yet. Switch it on in Your models.`
        : `Add the "Speech listener" from Add models first (about 150 MB).`));
    } else if (t.on) {
      const b = btn("Dry run", { kind: "o", icon: "flask" });
      b.addEventListener("click", () => act(b, slot, async () => {
        const j = await api("jobs", { kind: "speech", instance: instanceId() });
        location.hash = `#/plan/${j.job}`;
      }));
      parts.push(h("div.end", b));
    }
    parts.push(slot);
    if (!t.tools) parts.push(h("p.note", "This Siftar image has no speech tools. Use the standard Siftar image for the worker."));
    const zone = t.timezone ? ` (${t.timezone})` : "";
    parts.push(h("p.note", t.in_window
      ? `It is night now (${t.window}${zone}): written runs go ahead.`
      : `Written runs wait for the night window, ${t.window}${zone}. Dry runs work any time.`));
    const mins = Math.round((t.max_seconds || 600) / 60);
    parts.push(how("speech", `Siftar listens to the first ${mins} minutes of each video${t.language === "auto" ? ", in whatever language is spoken" : ""}. Videos with no sound, or too quiet to hold speech, are left alone. Siftar adds a block marked "Siftar: speech" at the end of each description and never changes what you wrote. If you edit or delete its block, Siftar leaves that video alone from then on. Undo takes the blocks back out. Speech that mentions a child stops the whole video: it gets no text and no Siftar tags. Pictures are skipped. Siftar never keeps what is said, and this page never shows it: counts only.`));
    return card("Speech in videos", ...parts);
  }

  function captionCard(t, ms) {
    const slot = h("div.slot");
    const ready = !!t.version;
    const sw = switchBox("caption-on", t.on, "Describe pictures", async (on) => {
      slot.replaceChildren();
      try {
        await api("text/caption", { on });
        render(true);
      } catch (e) {
        slot.replaceChildren(errorLine(e));
      }
    }, !ready && !t.on);
    const nightly = switchBox("caption-nightly", t.nightly, "Every night", async (on) => {
      slot.replaceChildren();
      try {
        await api("text/caption", { nightly: on });
        render(true);
      } catch (e) {
        slot.replaceChildren(errorLine(e));
      }
    }, !t.on);
    const parts = [h("div.counts.n",
      h("span", "Pictures with a Siftar description", nb(t.blocks || 0)),
      h("span", "Left as you changed them", nb(t.released || 0))),
      h("div.end", sw), h("div.end", nightly)];
    if (!ready) {
      const has = ms.some((m) => m.name === t.model);
      parts.push(h("p.note", has
        ? `The picture describer (${t.model}) isn't switched on yet. Switch it on in Your models.`
        : `Add the "Picture describer" from Add models first (about 1.7 GB).`));
    } else if (t.on) {
      const b = btn("Dry run", { kind: "o", icon: "flask" });
      b.addEventListener("click", () => act(b, slot, async () => {
        const j = await api("jobs", { kind: "caption", instance: instanceId() });
        location.hash = `#/plan/${j.job}`;
      }));
      parts.push(h("div.end", b));
    }
    parts.push(slot);
    const zone = t.timezone ? ` (${t.timezone})` : "";
    parts.push(h("p.note", t.in_window
      ? `It is night now (${t.window}${zone}): written runs go ahead.`
      : `Written runs wait for the night window, ${t.window}${zone}. Dry runs work any time.`));
    const c = t.captioner || {};
    if (c.state) {
      const more = c.state === "failed" && CAPTIONER_CODES[c.code] ? ` ${CAPTIONER_CODES[c.code]}` : "";
      const on = c.backend ? ` Last ran on ${backendName(c.backend)}.` : "";
      parts.push(h("p.note", `${CAPTIONER[c.state] || ""}${more}${on}`));
    } else {
      parts.push(h("p.note", "The captioner hasn't been seen yet. Start it with: docker compose --profile captions up -d"));
    }
    parts.push(how("caption", "The model runs in its own captioner service with no network at all. Siftar adds a block marked \"Siftar: description\" at the end of each description and never changes what you wrote. If you edit or delete its block, Siftar leaves that picture alone from then on. Undo takes the blocks back out. A description that mentions a child stops the whole picture: it gets no description and no Siftar tags. Videos are skipped. Siftar never keeps the descriptions, and this page never shows them: counts only."));
    return card("Describe pictures", ...parts);
  }

  function judgeCard(t) {
    const slot = h("div.slot");
    const send = async (body) => {
      slot.replaceChildren();
      try {
        await api("judge", body);
        render(true);
      } catch (e) {
        slot.replaceChildren(errorLine(e));
      }
    };
    const anyOn = t.models.some((m) => m.on);
    const parts = [
      h("p.say", "A large, slow picture model looks at each picture and says which of your tags fit. Its answer counts as one more model beside your taggers, which helps against wrong tags."),
      h("div.counts.n",
        h("span", "Tags it is asked about", nb(t.tags_asked || 0)),
        h("span", "Pictures stopped by its child-safety answer", nb(t.held || 0)))];
    for (const m of t.models) {
      const title = m.title || m.name;
      const ready = !!m.version;
      const dry = ready && m.on ? btn("Dry run", { kind: "o", icon: "flask" }) : null;
      if (dry) dry.addEventListener("click", () => act(dry, slot, async () => {
        const j = await api("jobs", { kind: "judge", instance: instanceId(), model: m.name });
        location.hash = `#/plan/${j.job}`;
      }));
      parts.push(h("div.wait",
        h("div.t", h("b", title),
          h("span.meta", ready
            ? `${m.name} ${m.version}. Pictures it has seen: ${num(m.pictures)} of ${num(t.library_pictures)}.`
            : `${m.name}. ${m.bytes ? `Add it from Add models first: ${gbytes(m.bytes)} to download, about ${gbytes(m.ram_bytes)} of memory while it runs.` : "Not in the models list yet."}`)),
        dry,
        switchBox(`judge-${m.name}`, m.on, "Use it", (on) => send({ model: m.name, on }), !ready && !m.on)));
    }
    parts.push(h("div.end", switchBox("judge-nightly", t.nightly, "Every night", (on) => send({ nightly: on }), !anyOn)));
    parts.push(h("div.end", switchBox("judge-allday", t.allday, "All day", (on) => send({ allday: on }), !anyOn)));
    parts.push(slot);
    if (anyOn && !t.can_change_a_tag) parts.push(h("p.note.warn", JUDGE_NO_EFFECT));
    if (anyOn && !t.safety_model) parts.push(checkLine("warn", "Needs a model with the child-safety labels",
      "It only sees pictures such a model has cleared. Switch one on in Models and use it in your tag mapping."));
    const zone = t.timezone ? ` (${t.timezone})` : "";
    parts.push(h("p.note", t.allday
      ? `It works all day. Every ${num(t.turn_minutes)} minutes it lets other jobs go first, then goes on by itself.`
      : t.in_window
        ? `It is night now (${t.window}${zone}): written runs go ahead.`
        : `Written runs wait for the night window, ${t.window}${zone}. Dry runs work any time.`));
    const c = t.captioner || {};
    if (anyOn && !c.state) parts.push(h("p.note", "The captioner hasn't been seen yet. Start it with: docker compose --profile captions up -d"));
    else if (anyOn && c.state === "failed" && CAPTIONER_CODES[c.code]) parts.push(h("p.note.warn", `${CAPTIONER[c.state]} ${CAPTIONER_CODES[c.code]}`));
    parts.push(how("judge", "One picture can take half a minute or more, so a large library takes weeks. Pictures where its answer can change a tag go first, and you can stop at any time. Switching it on or off changes how tags are worked out: Tag photos needs a new dry run, and Tag new uploads waits for that.",
      "It runs in the captioner service, with no network. It only sees pictures your child-safety models have cleared, and it is asked about minors again: anything but a clear no stops the picture for good. Videos are skipped. Siftar keeps its answers without the tag names, and this page shows counts only."));
    return card("Second opinion", ...parts);
  }

  SCREENS.models = async () => {
    const inst = instanceId();
    const [res, flow] = await Promise.all([api("models"), inst ? api(`steps?instance=${encodeURIComponent(inst)}`).catch(() => null) : null]);
    const looks = (m) => {
      if (m.status !== "active" || !flow) return "–";
      const x = flow.models.find((y) => y.name === m.name);
      if (x) return `${num(x.seen)} of ${num(x.total)}${x.videos_only ? " videos" : ""}${x.safety_only ? " (child-safety check only)" : ""}`;
      return flow.not_mapped.includes(m.name) ? "Not in your tag mapping" : "–";
    };
    const ms = res.models;
    const up = res.updates || { ready: [], held: [] };
    const slot = h("div.slot");
    const check = btn(up.checking ? "Checking…" : "Check for updates", { kind: "o", icon: "refresh", disabled: up.checking });
    check.addEventListener("click", () => act(check, slot, async () => {
      await api("models/check", {});
      render(true);
    }));
    const tab = ["add", "extras"].includes(routeArgs()[0]) ? routeArgs()[0] : "yours";
    const tabs = h("nav.tabs", { "aria-label": "Models" }, ...[["yours", "Your models", "#/models"], ["add", "Add models", "#/models/add"], ["extras", "Text, speech and more", "#/models/extras"]]
      .map(([k, label, href]) => h(k === tab ? "a.cur" : "a", { href, "aria-current": k === tab ? "page" : null }, label)));
    const out = [head("Models", tab === "yours" ? check : null), tabs, slot];
    if (tab === "add") {
      if (res.catalogue && res.catalogue.length) out.push(catalogueCard(res.catalogue, res.safety_model));
      return out;
    }
    if (tab === "extras") {
      if (res.routing) out.push(stylesCard(res.routing));
      try {
        const text = await api("text");
        out.push(textCard(text.ocr, ms));
        if (text.caption) out.push(captionCard(text.caption, ms));
        if (text.speech) out.push(speechCard(text.speech, ms));
        out.push(judgeCard(await api("judge")));
      } catch (e) {
        if (!(e instanceof ApiError)) throw e;
      }
      return [...out.slice(0, 3), h("div.masonry", ...out.slice(3))];
    }
    const active = ms.find((m) => m.status === "active" && m.backend);
    const lc = up.last_check;
    let checked;
    if (up.checking) checked = "Checking for new versions now. This page updates when it's done.";
    else if (!lc) checked = "Not checked for new versions yet.";
    else {
      const found = lc.found ? `found ${num(lc.found)} new ${lc.found === 1 ? "version" : "versions"}` : "nothing new";
      const failed = lc.failed ? `, ${num(lc.failed)} couldn't be downloaded safely` : "";
      const skipped = lc.skipped ? `, ${num(lc.skipped)} skipped for lack of disk space` : "";
      checked = `Last checked ${when(lc.at)}: ${found}${failed}${skipped}.`;
    }
    const ls = up.last_switch;
    const recent = [];
    if (ls && !ls.undone && ls.can_switch_back) {
      const back = btn("Switch back…", { kind: "g", icon: "undo" });
      const bslot = h("div.slot");
      back.addEventListener("click", () => act(back, bslot, async () => {
        if (await switchBack(ls.job)) render(true);
      }));
      recent.push(h("section.card.job",
        ls.to
          ? h("h3", `${ls.name} switched to version ${ls.to}`, pill("In use", "p"))
          : h("h3", `${ls.name} switched off`, pill("Off", null)),
        h("div.act", back),
        h("p", ls.to
          ? `${words(when(ls.at) || "recently")}${ls.from ? `, from version ${ls.from}` : ""}. The old version is kept, so switching back is instant.`
          : `${words(when(ls.at) || "recently")}. Version ${ls.from} is kept, so switching it back on is instant.`),
        bslot));
    }
    const updates = card("Updates",
      h("p.say", checked),
      h("p.note", POLICY[up.policy] || POLICY.notify),
      up.test_pictures_set ? null : how("updates", "Tip: point test_images in Siftar's settings at a folder of public, safe-for-work pictures to test new versions on real scenes as well as generated ones."));
    out.push(...recent);
    // One you switched off yourself isn't news: its row below has the button.
    for (const u of up.ready) if (!u.switched_off) out.push(updateCard(u, h("div")));
    if (up.held.length) {
      const hs = h("div");
      out.push(card("Not switched on", ...up.held.map((x) => heldLine(x, hs)), hs));
    }

    if (!ms.length) {
      out.push(card(null, h("p.say", "No models yet. ", h("a", { href: "#/models/add" }, "Add one"), ", or add your own manifest and run siftar models fetch on the server.")));
    } else {
      const tslot = h("div.slot");
      out.push(h("section.card", tslot, h("div.mods", ...ms.map((m) => {
        const [label, kind] = STATUS_PILL[m.status] || [words(m.status), null];
        const x = flow && m.status === "active" ? flow.models.find((y) => y.name === m.name) : null;
        const same = ms.filter((y) => y.name === m.name);
        const isOff = m.status === "tested" && !same.some((y) => y.status === "active");
        const acts = [];
        if (m.status === "active") {
          const off = btn("Switch off…", { kind: "g" });
          off.addEventListener("click", () => act(off, tslot, () => switchOff(m.name)));
          acts.push(off);
        }
        const u = up.ready.find((y) => y.name === m.name && y.to === m.version);
        if (u) acts.push(switchOnButton(u, tslot, { kind: "o" }));
        if (m.status !== "deleting") {
          const del = btn("Delete…", { kind: "g", icon: "trash", title: `Delete ${m.name} ${m.version}` });
          del.addEventListener("click", () => act(del, tslot, () => deleteModel(m, same.length > 1)));
          acts.push(del);
        }
        const forWhat = m.every_style ? (m.styles && m.styles.length ? "Every style (it knows child-safety labels)" : "Every style") : styleList(m.styles);
        const facts = [`Version ${m.version}`, forWhat, m.backend ? `runs on ${backendName(m.backend)}` : null, m.test ? (m.test.passed ? "self-test passed" : "self-test failed") : null, m.bytes ? `${diskSize(m.bytes)} on disk` : null].filter(Boolean).join(", ");
        return h("div.mod",
          h("span.ic", icon("chip")),
          h("div.t", h("b", m.name, " ", pill(m.status === "active" ? "On" : isOff ? "Off" : label, isOff ? null : kind)), h("span", facts),
            m.status === "deleting" ? h("span", "Siftar's downloader is removing its files. If this stays for more than a few minutes, check that the fetcher is running.") : null),
          h("div.seen", x ? h("span.n", x.total && LOOKED(x) ? `Looked at all ${num(x.total)}` : `Looked at ${looks(m)}`) : looks(m) !== "–" ? h("span", looks(m)) : null, x && x.total && !LOOKED(x) ? bar(x.seen, x.total, `${m.name} has looked at`) : null),
          h("div.acts", ...acts));
      }))));
    }
    out.push(updates);
    out.push(h("p.note", "Every model file is checked against its fingerprint before it runs. A new version must agree with the one in use on at least the set share of tags, and keep every safety label, before it can be switched on."));
    return out;
  };

  // ------------------------------------------------------------- settings
  //
  // Settings is split into sections, each with its own route
  // (#/settings, #/settings/servers, #/settings/security, ...). A section is
  // [key, label, async render(query)] and returns an array of nodes. "general"
  // is the default and lives at plain #/settings.

  function themeChips() {
    const theme = localStorage.getItem(THEME) || "system";
    const box = h("div.chips", { role: "group", "aria-label": "Theme" },
      ...[["system", "Match device"], ["light", "Light"], ["dark", "Dark"]].map(([k, label]) =>
        h(theme === k ? "button.chip.cur" : "button.chip", {
          type: "button", "aria-pressed": theme === k ? "true" : "false",
          onclick: () => {
            if (k === "system") localStorage.removeItem(THEME); else localStorage.setItem(THEME, k);
            applyTheme();
            const next = themeChips();
            box.replaceWith(next);
            next.querySelector(".chip.cur").focus();
          },
        }, label)));
    return box;
  }

  function loadCard(st) {
    const now = st.effort;
    const at = st.models_at_once || 1;
    const again = (sel) => {
      const next = loadCard(st);
      box.replaceWith(next);
      next.querySelector(`${sel} .chip.cur`).focus();
    };
    // Settings doesn't redraw by itself, so the card replaces itself.
    const slot = h("div.slot", { role: "status" });
    const cur = EFFORT.find(([k]) => k === now) || EFFORT[0];
    const chips = EFFORT.map(([k, label]) => {
      const b = h(k === cur[0] ? "button.chip.cur" : "button.chip", {
        type: "button", "aria-pressed": k === cur[0] ? "true" : "false",
        onclick: () => act(b, slot, async () => {
          const r = await api("effort", { level: k });
          st.effort = r.effort;
          again(".load");
        }),
      }, label);
      return b;
    });
    const several = [1, 2, 3, 4].map((n) => {
      const b = h(n === at ? "button.chip.cur" : "button.chip", {
        type: "button", "aria-pressed": n === at ? "true" : "false",
        onclick: () => act(b, slot, async () => {
          st.models_at_once = (await api("models-at-once", { models: n })).models_at_once;
          st.models_lowered_at = null;
          again(".atonce");
        }),
      }, n === 1 ? "One at a time" : `Up to ${n}`);
      return b;
    });
    const box = card("Server load",
      h("p", "How much of the time Siftar keeps your server busy while models look at your photos and videos."),
      h("div.chips.load", { role: "group", "aria-label": "Server load" }, ...chips),
      h("p", cur[2]),
      slot,
      h("p.note", "A change takes effect right away, also for a job that is running. The tags come out the same. It doesn't change how much memory a model needs, and it doesn't slow down copying between servers or writing tags."),
      h("h3.second", "Models at once"),
      h("p", "How many models may look at your photos at the same time."),
      h("div.chips.atonce", { role: "group", "aria-label": "Models at once" }, ...several),
      st.models_lowered_at ? h("p.note.warn", `Siftar went back to one at a time ${when(st.models_lowered_at)}: its worker stopped twice while several models were running, most likely because it ran out of memory.`) : null,
      at > 1 && now !== "full" ? h("p.note.warn", "Below full speed, models still work one at a time.") : null,
      h("p.note", at > 1
        ? "Each model keeps its own memory, so the worker's memory limit (mem_limit in compose.yaml) must have room for all of them. On one graphics card, or a processor that is already busy, several at once may not finish any sooner. Only looking at photos runs side by side; everything that writes to Immich still runs one job at a time."
        : "One at a time is right for most servers. More can finish sooner on a server with processor cores and memory to spare."));
    return box;
  }

  async function generalSection() {
    const st = S.status;
    return [
      card("Look", themeChips()),
      loadCard(st),
      card("Safety",
        checkLine("ok", "Write limit", `Up to ${num(st.write_cap_per_minute)} writes a minute and ${num(st.write_cap_per_run)} in one run.`),
        checkLine("ok", "Child-safety filter", "Always on. It can't be turned off."),
        checkLine("ok", "Dry run first", "Every job starts as a dry run.")),
      h("p.note", "Limits and schedules are set in Siftar's settings file."),
    ];
  }

  // --------------------------------------------- settings: Immich servers
  //
  // Add, test, edit and remove Immich servers. An API key is typed once and
  // sent once, to be sealed for Siftar's worker; it never comes back to this
  // page. Saving needs a passed connection test of exactly what is saved.

  const CHANGE_WORDS = { add: "Added", edit: "Changed", remove: "Removed", undo: "Undo", version: "Immich update accepted", patch: "Small Immich update", link: "Browser address changed" };

  async function serversSection(query) {
    const [data, st] = [await api("servers"), S.status];
    const first = query.get("first") === "1" || !data.servers.length;
    const out = [];
    const slot = h("div.slot");

    if (first) {
      out.push(card(data.servers.length ? "Add another Immich server" : "Add your first Immich server",
        h("p.say", "Siftar works on your Immich library through Immich's own API. Give it the server's address and an API key, test the connection, then save."),
        h("p.note", "To make an API key: in Immich, open Account settings > API keys > New API key. Copy the key once it is shown; Immich doesn't show it again.")));
    } else {
      out.push(h("p.say", `${data.servers.length === 1 ? "One Immich server" : `${num(data.servers.length)} Immich servers`} set up. Keys are kept sealed for Siftar's worker and are never shown here.`));
    }
    if (data.keyring !== "ready") {
      out.push(card(null, checkLine("warn", "Waiting for Siftar's worker",
        "The worker keeps API keys safe, and it isn't ready yet. Check that Siftar's worker is running and that its keyring folder belongs to user 1000 (see the install guide), then reload this page.")));
    } else if (data.servers.some((x) => x.key === "needs_new")) {
      out.push(card(null, checkLine("warn", "Some servers need their API key again",
        "Siftar's key folder was replaced, so keys saved before can't be opened. Jobs on those servers wait until you type the key again. Nothing in Immich changed.")));
    }

    const add = btn("Add server", { icon: "plus", disabled: data.keyring !== "ready",
      onclick: async () => { if (await serverDialog(null)) render(true); } });
    out.push(h("div.head", h("h2.sub", "Servers"), h("div.end", add)));

    if (!data.servers.length) {
      out.push(card(null, h("p.note", "No servers yet.")));
    }
    for (const x of data.servers) out.push(serverCard(x, data, slot));
    out.push(slot);

    if (data.servers.length) out.push(updatesCard(data));
    if (data.changes.length) out.push(changesCard(data.changes));
    out.push(h("p.note", "Plain http is only allowed for addresses on your home network. Anything else needs https with a valid certificate. Siftar's worker makes every connection; this page never talks to Immich."));
    if (st && first && data.servers.length) {
      out.push(h("div.head", linkBtn("Go to the overview", "#/overview", "g")));
    }
    return out;
  }

  function serverCard(x, data, slot) {
    const pills = [healthPill(x)];
    if (x.source === "file") pills.push(pill("Set in settings file"));
    if (x.key === "needs_new") pills.push(pill("Needs its key again", "warn"));
    const acts = [];
    acts.push(btn("Test", { kind: "g", icon: "refresh", onclick: (e) => act(e.currentTarget, slot, async () => {
      const res = await runCheck({ name: x.id });
      slot.replaceChildren(checkResult(res, x.id, "Jobs on it wait until you accept that."));
      if (updated(res)) slot.appendChild(h("div.end", acceptButton(x, res, slot)));
    }) }));
    acts.push(btn(x.source === "file" ? "Move to this page" : "Edit", { kind: "g",
      disabled: data.keyring !== "ready",
      onclick: async () => { if (await serverDialog(x)) render(true); } }));
    acts.push(btn("Browser address", { kind: "g", onclick: async () => { if (await linkDialog(x)) render(true); } }));
    if (x.source === "web") {
      acts.push(btn("Remove", { kind: "x", icon: "trash", onclick: (e) => act(e.currentTarget, slot, async () => {
        const ok = await confirmDialog({
          title: `Remove ${x.id}?`,
          body: [x.in_use ? `${num(x.in_use)} jobs still use ${x.id}. Let them finish or stop them first.`
            : `Siftar stops using ${x.id}. Nothing in Immich changes, and Siftar's history for it is kept. You can undo this below.`],
          ok: "Remove", danger: true, typeToConfirm: x.in_use ? null : x.id,
        });
        if (!ok || x.in_use) return;
        await api(`servers/${encodeURIComponent(x.id)}/remove`, { confirm_name: x.id });
        await refresh();
        render(true);
      }) }));
    }
    return h("section.card.srv",
      h("div.job",
        h("h3", x.id, ...pills),
        h("div.act", ...acts),
        h("p", x.url),
        x.open_url ? h("p", `Links open ${x.open_url}`)
          : dockerName(x.url) ? h("p.note.warn", "Links to Immich open this address too, and your browser may not know it. Set the address you open Immich with under Browser address.") : null,
        h("p", x.roles.map(roleName).join(", ") || "Nothing allowed yet"),
        h("p.note", x.server_version ? `Immich ${x.server_version}. The key's account is checked before every batch.` : "Immich version and account not checked yet. Press Test."),
        autotagRow(x.id)));
  }

  // A name without a dot, like immich-server: mostly known only inside Docker.
  const dockerName = (url) => { try { return /^[^.:[\]]+$/.test(new URL(url).hostname); } catch { return false; } };

  const linkInput = (value) => h("input.in", { id: "srv-open", type: "url", autocomplete: "off", spellcheck: "false",
    maxlength: 2048, placeholder: "https://photos.example.com", value, "aria-describedby": "srv-open-n" });

  // Where links to a server open. Siftar never calls it, so there is no test.
  // Resolves true when something was saved.
  function linkDialog(x) {
    return new Promise((resolve) => {
      const d = h("dialog", { "aria-labelledby": "link-t" });
      const done = (v) => { d.close(); d.remove(); resolve(v); };
      const input = linkInput(x.open_url || "");
      const slot = h("div.slot");
      const save = h("button.btn", { type: "submit" }, "Save");
      d.appendChild(h("form", {
        method: "dialog",
        novalidate: true,
        onsubmit: (e) => {
          e.preventDefault();
          act(save, slot, async () => {
            await api(`servers/${encodeURIComponent(x.id)}/link`, { open_url: input.value.trim() });
            await refresh();
            done(true);
          });
        },
      },
      h("h2", { id: "link-t" }, `Browser address of ${x.id}`),
      h("p.say", `Siftar itself reaches this server at ${x.url}. That stays as it is.`),
      h("label.f", { for: "srv-open" }, "Address in your browser", input),
      h("p.note", { id: "srv-open-n" }, "The address you open Immich with yourself, like https://photos.example.com. You can paste the address of any page in Immich. Leave it empty to use the address above."),
      slot,
      h("div.end", btn("Cancel", { kind: "g", onclick: () => done(false) }), save)));
      d.addEventListener("cancel", (e) => { e.preventDefault(); done(false); });
      document.body.appendChild(d);
      d.showModal();
      input.focus();
    });
  }

  // A passed test of a server that only differs by its Immich version.
  const updated = (res) => res.state === "ok" && res.same && res.same.account && !res.same.version && res.tested;
  const acceptVersion = (name, res, jobs) => api(`servers/${encodeURIComponent(name)}/accept`,
    { check: res.id, old: res.pinned_version, new: res.server_version, jobs });

  // Under a server's Test: take over the version that test just found, and let
  // the jobs go on that wait for it. While Siftar is paused they stay as they are.
  function acceptButton(x, res, slot) {
    const waits = S.status?.paused ? [] : res.jobs;
    const which = waits.length === 1 ? `job #${waits[0]}` : `${num(waits.length)} jobs`;
    const b = btn(`Accept Immich ${res.server_version}${waits.length ? ` and continue ${which}` : ""}`, { icon: "check" });
    b.addEventListener("click", () => act(b, h("div"), async () => {
      let done;
      try {
        done = await acceptVersion(x.id, res, waits);
      } catch (e) {
        slot.replaceChildren(errorLine(e));
        return;
      }
      await refresh();
      await render(true);
      const n = done.jobs.length;
      toast(`${x.id}: Immich ${res.server_version} accepted.${n ? ` ${n === 1 ? `Job #${done.jobs[0]} goes` : `${num(n)} jobs go`} on.` : ""}`,
        n || res.jobs.length ? linkBtn("Open jobs", "#/jobs", "o") : null);
    }));
    return b;
  }

  // The server's Tag new uploads switch, from the status the shell keeps.
  function autotagRow(id) {
    const i = ((S.status && S.status.instances) || []).find((s) => s.id === id);
    return i && i.autotag ? h("div.at-row", autotagCard(i, true)) : null;
  }

  function healthPill(x) {
    return x.health && x.health.state === "ok" ? pill("Reachable", "ok")
      : x.health && x.health.state === "failing" ? pill("Can't reach it", "warn")
        : pill("Not checked lately");
  }

  // What to do after a small Immich update. Off: ask, as for any other update.
  function updatesCard(data) {
    const slot = h("div.slot");
    return card("After an Immich update",
      switchBox("srv-patches", data.take_patches, "Carry on by itself after small updates", (on) => {
        const box = document.getElementById("srv-patches");
        act(box, slot, async () => {
          try {
            await api("servers/patches", { on });
          } catch (e) {
            box.checked = !on;
            throw e;
          }
          await render(true);
        });
      }),
      h("p.note", `${data.take_patches ? "On" : "Off"}. Small means that only the last number changes, like 4.0.0 to 4.0.1. ${data.take_patches ? "Jobs go on, and the update is listed under Recent changes." : "Now jobs pause after every Immich update, and one press on the job accepts it."} A change in the first or second number always asks. A key for a different Immich account always stops the job.`),
      slot);
  }

  function changesCard(changes) {
    const slot = h("div.slot");
    return card("Recent changes",
      h("div.scroll", h("table",
        h("thead", h("tr", h("th", "When"), h("th", "Server"), h("th", "Change"), h("th.r", ""))),
        h("tbody", ...changes.map((c) => h("tr",
          h("td", when(c.at)),
          h("td", h("b", c.instance)),
          h("td", CHANGE_WORDS[c.kind] || words(c.kind), c.versions ? `: ${c.versions.join(" to ")}` : null),
          h("td.r", c.undone ? pill("Undone")
            : c.can_undo ? btn("Undo", { kind: "g", icon: "undo", onclick: (e) => act(e.currentTarget, slot, async () => {
              const ok = await confirmDialog({
                title: `Undo this change to ${c.instance}?`,
                body: [c.link ? `Links to ${c.instance} open where they did before.`
                  : c.kind === "add" ? `Siftar stops using ${c.instance} again.`
                  : c.kind === "remove" ? `${c.instance} comes back with its saved key.`
                    : `${c.instance} goes back to its address, key and settings from before.`],
                ok: "Undo",
              });
              if (!ok) return;
              await api(`servers/changes/${c.id}/undo`, {});
              await refresh();
              render(true);
            }) }) : null)))))),
      slot);
  }

  // Ask the worker to test a server, and wait for its answer (about 30 s at most).
  async function runCheck(body, onWait) {
    const { check } = await api("servers/check", body);
    for (let i = 0; i < 40; i++) {
      await new Promise((r) => setTimeout(r, i < 5 ? 600 : 1000));
      const res = await api(`servers/checks/${check}`);
      if (res.state === "ok" || res.state === "failed") return res;
      if (i === 8 && onWait) onWait();
    }
    return { id: check, state: "waiting" };
  }

  function checkResult(res, name, accept = "Saving accepts the new version.") {
    if (res.state === "waiting") {
      return h("div.error.warn", { role: "status" }, icon("alert"),
        h("span", "Siftar's worker hasn't answered yet. Check that it's running, then test again."));
    }
    if (res.state === "failed") {
      return h("div.error", { role: "alert" }, icon("alert"),
        h("span", CHECK_FAILS[res.code] || "The test didn't pass."));
    }
    const ic = icon("check");
    ic.classList.add("ok");
    const extra = [];
    if (res.same && !res.same.account) extra.push(h("div.note.warn", `This key belongs to a different Immich account than before. Saving needs the name ${name} typed.`));
    else if (res.same && !res.same.version) {
      extra.push(h("div.note", `Siftar knew version ${res.pinned_version}. ${accept}`));
      if (!res.tested) extra.push(h("div.note.warn", "This Siftar version isn't tested with that Immich version yet. Look for a Siftar update first. To go on anyway, use Edit, Test connection and Save."));
    }
    return h("div.check", { role: "status" }, ic,
      h("div", h("b", `Connected to Immich ${res.server_version}`), ...extra));
  }

  // The add / edit dialog. Resolves true when something was saved.
  function serverDialog(x) {
    const adding = !x;
    const moving = x && x.source === "file";
    return new Promise((resolve) => {
      const d = h("dialog.wide", { "aria-labelledby": "srv-t" });
      const done = (v) => { d.close(); d.remove(); resolve(v); };
      const name = h("input.in", { id: "srv-name", type: "text", autocomplete: "off", spellcheck: "false",
        maxlength: 32, placeholder: "archive", value: x ? x.id : "", disabled: !adding,
        "aria-describedby": "srv-name-n" });
      const url = h("input.in", { id: "srv-url", type: "url", autocomplete: "off", spellcheck: "false",
        placeholder: "http://immich-server:2283", value: x ? x.url : "", "aria-describedby": "srv-url-n" });
      const ml = h("input.in", { id: "srv-ml", type: "url", autocomplete: "off", spellcheck: "false",
        placeholder: "http://immich-machine-learning:3003", value: x && x.ml_url ? x.ml_url : "", "aria-describedby": "srv-ml-n" });
      const open = adding ? linkInput("") : null;
      const key = h("input.in", { id: "srv-key", type: "password", autocomplete: "off", spellcheck: "false",
        placeholder: adding || moving ? "" : "Leave empty to keep the saved key", "aria-describedby": "srv-key-n" });
      const boxes = ROLES.map(([r, label, hint]) => {
        const cb = h("input", { type: "checkbox", value: r, checked: x ? x.roles.includes(r) : r === "tag" || r === "reorganize" });
        return h("label.cb", cb, h("span", h("b", label), h("span.note", hint)));
      });
      const confirm = h("input.in", { id: "srv-confirm", type: "text", autocomplete: "off", spellcheck: "false" });
      const confirmRow = h("label.f", { for: "srv-confirm", hidden: true }, `Type ${x ? x.id : "the name"} to confirm the new account`, confirm);
      const result = h("div", { "aria-live": "polite" });
      const errSlot = h("div.slot");
      const test = btn("Test connection", { kind: "g", icon: "refresh" });
      const save = btn("Save", { icon: "save", disabled: true });
      let passed = null; // the check that passed, for exactly these fields

      const fields = () => {
        const roles = boxes.map((b) => b.querySelector("input")).filter((c) => c.checked).map((c) => c.value);
        return { name: name.value.trim(), url: url.value.trim().replace(/\/+$/, ""), key: key.value.trim(), roles };
      };
      const stale = () => {
        // Any change to the address, key or name means testing again.
        passed = null;
        save.disabled = true;
        confirmRow.hidden = true;
        result.replaceChildren();
      };
      for (const el of [name, url, key]) el.addEventListener("input", stale);
      confirm.addEventListener("input", () => {
        save.disabled = !passed || confirm.value.trim() !== fields().name;
      });

      test.addEventListener("click", () => act(test, errSlot, async () => {
        stale();
        const f = fields();
        if ((adding || moving) && !f.key) throw new ApiError("key_required", 0);
        if (adding && !f.url) throw new ApiError("url_required", 0);
        const body = { name: f.name, adding };
        if (adding || f.url !== x.url) body.url = f.url;
        if (f.key) body.api_key = f.key;
        if (!adding && !moving && !f.key && f.url === x.url) delete body.url;
        save.disabled = true;
        result.replaceChildren(h("p.note", "Testing. Siftar's worker is calling the server…"));
        const res = await runCheck(body, () => result.replaceChildren(h("p.note", "Still testing. This can take up to 30 seconds…")));
        result.replaceChildren(checkResult(res, f.name));
        if (res.state !== "ok") return;
        passed = res.id;
        // The key has been sealed for the worker; this page lets go of it.
        if (f.key) { key.value = ""; key.placeholder = "Key tested and kept for saving"; }
        const newAccount = res.same && !res.same.account;
        confirmRow.hidden = !newAccount;
        save.disabled = newAccount;
        (newAccount ? confirm : save).focus();
      }));

      save.addEventListener("click", () => act(save, errSlot, async () => {
        const f = fields();
        const body = { name: f.name, check: passed, roles: f.roles };
        const mlv = ml.value.trim().replace(/\/+$/, "");
        if (adding ? mlv : mlv !== (x.ml_url || "")) body.ml_url = mlv;
        if (open) body.open_url = open.value.trim();
        if (!confirmRow.hidden) body.confirm_name = confirm.value.trim();
        await api("servers", body);
        await refresh();
        done(true);
      }));

      add(d, [
        h("h2", { id: "srv-t" }, adding ? "Add an Immich server" : moving ? `Move ${x.id} to this page` : `Edit ${x.id}`),
        moving ? h("p.say", "This server is set in Siftar's settings file. Type its API key here to keep it on this page instead; then you can delete its key file and its block in the settings file.") : null,
        h("label.f", { for: "srv-name" }, "Name", name),
        h("p.note", { id: "srv-name-n" }, adding ? "A short name for Siftar's pages and history, like archive. Lowercase letters, numbers and dashes." : "The name can't change, because Siftar's history uses it."),
        h("label.f", { for: "srv-url" }, "Address", url),
        h("p.note", { id: "srv-url-n" }, "The address Siftar's worker uses to reach Immich."),
        open ? h("label.f", { for: "srv-open" }, "Address in your browser (optional)", open) : null,
        open ? h("p.note", { id: "srv-open-n" }, "The address you open Immich with yourself, like https://photos.example.com. Links on Siftar's pages open there. Leave it empty if it's the same as the address above.") : null,
        h("label.f", { for: "srv-key" }, "API key", key),
        h("p.note", { id: "srv-key-n" }, "Sent once, sealed so only Siftar's worker can read it, and never shown again."),
        h("label.f", { for: "srv-ml" }, "Machine-learning address (optional)", ml),
        h("p.note", { id: "srv-ml-n" }, "Immich's machine-learning service. With it, Siftar sorts items by style and runs only the models made for each. It needs no key."),
        h("fieldset.roles", h("legend", "Siftar may"), ...boxes),
        confirmRow,
        result, errSlot,
        h("div.end", btn("Cancel", { kind: "g", onclick: () => done(false) }), test, save),
      ]);
      d.addEventListener("cancel", (e) => { e.preventDefault(); done(false); });
      document.body.appendChild(d);
      d.showModal();
      (adding ? name : moving ? key : url).focus();
    });
  }

  // ------------------------------------------------------ settings: security
  //
  // The signed-in account: password, two-factor, recovery codes, passkeys and
  // other signed-in browsers. Every change asks for the password again. The
  // server never sends a password or secret back, only dates, on/off and
  // counts; new recovery codes are shown once and never again.

  // A dialog that asks for the password (and a code, when two-factor is on).
  // Resolves { password, code } or null when cancelled.
  function passwordDialog({ title, body, ok, danger, needCode, codeNote }) {
    return new Promise((resolve) => {
      const d = h("dialog", { "aria-labelledby": "pw-t" });
      const done = (v) => { d.close(); d.remove(); resolve(v); };
      const pw = h("input.in", { id: "pw-cur", type: "password", autocomplete: "current-password", required: true });
      const code = needCode
        ? h("input.in", { id: "pw-code", type: "text", inputmode: "text", autocomplete: "one-time-code", spellcheck: "false", required: true })
        : null;
      const main = h(danger ? "button.btn.x" : "button.btn", { type: "submit" }, ok);
      const form = h("form", {
        method: "dialog",
        onsubmit: (e) => {
          e.preventDefault();
          if (!pw.value || (code && !code.value.trim())) return;
          done({ password: pw.value, code: code ? code.value.replace(/\s+/g, "") : undefined });
        },
      },
      h("h2", { id: "pw-t" }, title),
      ...[].concat(body || []).map((p) => (p instanceof Node ? p : h("p.say", p))),
      h("label.f", { for: "pw-cur" }, "Your password", pw),
      code ? h("label.f", { for: "pw-code" }, "Code from your authenticator app, or a recovery code", code) : null,
      code && codeNote ? h("p.note", codeNote) : null,
      h("div.end", btn("Cancel", { kind: "g", onclick: () => done(null) }), main));
      d.appendChild(form);
      d.addEventListener("cancel", (e) => { e.preventDefault(); done(null); });
      document.body.appendChild(d);
      d.showModal();
      pw.focus();
    });
  }

  // Shows new recovery codes once, with a way to copy or save them.
  function recoveryCodesDialog(codes) {
    return new Promise((resolve) => {
      const d = h("dialog", { "aria-labelledby": "rc-t" });
      let text = codes.join("\n");
      // Forget the codes as soon as the dialog closes.
      const done = () => { d.close(); d.remove(); codes.length = 0; text = ""; resolve(); };
      const status = h("p.note", { role: "status" });
      const saved = h("input", { type: "checkbox", id: "rc-saved" });
      const close = btn("Done", { onclick: done });
      close.disabled = true;
      saved.addEventListener("change", () => { close.disabled = !saved.checked; });
      add(d, [
        h("h2", { id: "rc-t" }, "Your new recovery codes"),
        h("p.say", "Each code works once, in place of an authenticator code, if you lose your phone. Keep them somewhere safe, away from this computer. They won't be shown again, and your old codes no longer work."),
        h("ol.codes.n", ...codes.map((c) => h("li", c))),
        h("div.head",
          btn("Copy", { kind: "g", onclick: async () => {
            try { await navigator.clipboard.writeText(text); status.textContent = "Copied."; }
            catch { status.textContent = "Couldn't copy. Select the codes and copy them by hand."; }
          } }),
          btn("Save as a file", { kind: "g", onclick: () => {
            const a = h("a", { href: URL.createObjectURL(new Blob([text + "\n"], { type: "text/plain" })), download: "siftar-recovery-codes.txt" });
            document.body.appendChild(a); a.click(); a.remove();
            setTimeout(() => URL.revokeObjectURL(a.href), 1000);
          } })),
        status,
        h("label.sw", { for: "rc-saved" }, saved, h("span.track"), h("span.lbl", "I've saved these codes")),
        h("div.end", close),
      ]);
      // Escape doesn't close it: the codes must not vanish by accident.
      d.addEventListener("cancel", (e) => e.preventDefault());
      document.body.appendChild(d);
      d.showModal();
    });
  }

  function passwordCard(sec) {
    const cur = h("input.in", { id: "pw-old", type: "password", autocomplete: "current-password", required: true });
    const nw = h("input.in", { id: "pw-new", type: "password", autocomplete: "new-password", required: true, minlength: "12", "aria-describedby": "pw-rule" });
    const again = h("input.in", { id: "pw-again", type: "password", autocomplete: "new-password", required: true });
    const slot = h("div.slot", { role: "status" }, flashFor("password"));
    const submit = h("button.btn", { type: "submit" }, "Change password");
    const form = h("form.ed", {
      onsubmit: (e) => {
        e.preventDefault();
        slot.replaceChildren();
        if (nw.value.length < 12) { slot.replaceChildren(h("p.note.err", "The new password needs at least 12 characters.")); return; }
        if (nw.value !== again.value) { slot.replaceChildren(h("p.note.err", "The two new passwords don't match.")); return; }
        if (nw.value === cur.value) { slot.replaceChildren(h("p.note.err", "The new password is the same as the old one.")); return; }
        act(submit, slot, async () => {
          const r = await api("auth/password", { current: cur.value, new: nw.value });
          form.reset();
          await refreshSecurity("password", checkLine("ok", "Password changed.",
            r.signed_out ? `${num(r.signed_out)} other ${r.signed_out === 1 ? "browser was" : "browsers were"} signed out.` : "No other browsers were signed in."));
        });
      },
    },
    h("p.note", sec.password_changed_at ? `Last changed ${when(sec.password_changed_at)}.` : "Set when you first set up Siftar."),
    h("div.g3",
      h("label.f", { for: "pw-old" }, "Current password", cur),
      h("label.f", { for: "pw-new" }, "New password", nw),
      h("label.f", { for: "pw-again" }, "New password again", again)),
    h("p.note", { id: "pw-rule" }, "At least 12 characters. A few unrelated words make a strong password that's easy to remember. Changing it signs out every other browser."),
    h("div.head", submit),
    slot);
    return card("Password", form);
  }

  // The address for "Forgot password?" links. The page never gets the saved
  // address back, only whether there is one.
  function emailCard(mail) {
    const slot = h("div.slot", { role: "status" }, flashFor("email"));
    const addr = h("input.in", { id: "em-addr", type: "email", autocomplete: "email", maxlength: "254", spellcheck: "false", required: true });
    const save = h("button.btn", { type: "submit" }, mail.email_set ? "Replace address" : "Save address");
    const ready = mail.configured && mail.public_url_set;
    const status = !mail.configured
      ? checkLine("warn", "Email isn't set up on this server", "Add a [mail] section to Siftar's settings file to send reset links (see the install guide).")
      : !mail.public_url_set
        ? checkLine("warn", "Siftar's web address isn't set", "Reset links need [api] public_url in the settings file, so they always point to the real page.")
        : checkLine("ok", "Email is set up", "Forgot password? on the sign-in screen sends a one-time link to the address below.");
    const form = h("form.ed", {
      onsubmit: async (e) => {
        e.preventDefault();
        slot.replaceChildren();
        const ok = await passwordDialog({ title: "Save this address?", body: "Reset links will go to this address.", ok: "Save" });
        if (!ok) return;
        act(save, slot, async () => {
          await api("auth/email", { password: ok.password, email: addr.value.trim() });
          await refreshSecurity("email", checkLine("ok", "Address saved.", ready ? "Press Send test email to check it arrives." : ""));
        });
      },
    },
    h("p.note", mail.email_set ? "An address is saved. For privacy it isn't shown here." : "No address saved yet."),
    h("label.f", { for: "em-addr" }, mail.email_set ? "New address" : "Email address", addr),
    h("div.head", save,
      mail.email_set ? btn("Remove address", { kind: "g", onclick: async (e) => {
        const b = e.currentTarget;
        const ok = await passwordDialog({ title: "Remove the address?", body: "Forgot password? will stop working until you add one again.", ok: "Remove", danger: true });
        if (!ok) return;
        act(b, slot, async () => {
          await api("auth/email", { password: ok.password, email: "" });
          await refreshSecurity("email", checkLine("ok", "Address removed."));
        });
      } }) : null,
      mail.email_set && mail.configured ? btn("Send test email", { kind: "g", onclick: async (e) => {
        const b = e.currentTarget;
        const ok = await passwordDialog({ title: "Send a test email?", body: "Siftar sends a short test message to the saved address.", ok: "Send" });
        if (!ok) return;
        act(b, slot, async () => {
          await api("auth/mail/test", { password: ok.password });
          slot.replaceChildren(checkLine("ok", "Test email sent.", "If it doesn't arrive, check spam and the mail settings on the server."));
        });
      } }) : null),
    slot);
    return card("Email for password reset", status, form);
  }

  // The QR code (and the key to type in by hand) and one code to prove the
  // app works. Resolves the new recovery codes, or null when cancelled.
  function totpDialog(begin) {
    return new Promise((resolve) => {
      const d = h("dialog", { "aria-labelledby": "tf-t" });
      const done = (v) => { d.close(); d.remove(); resolve(v); };
      const code = h("input.in", {
        id: "tf-code", type: "text", inputmode: "numeric", autocomplete: "one-time-code",
        pattern: "[0-9 ]{6,7}", maxlength: "7", required: true,
      });
      const slot = h("div.slot", { role: "status" });
      const main = h("button.btn", { type: "submit" }, "Turn on");
      const form = h("form", {
        onsubmit: (e) => {
          e.preventDefault();
          act(main, slot, async () => done(await totpEnable(code.value)));
        },
      },
      h("h2", { id: "tf-t" }, "Scan this with your authenticator app"),
      h("p.say", "Any app that makes 6-digit codes works, for example a password manager."),
      h("div.qr-box", qrSvg(begin.qr)),
      h("details", h("summary", "Can't scan it? Type this key instead"), h("p.key.n", totpKey(begin.secret))),
      h("label.f", { for: "tf-code" }, "6-digit code from the app", code),
      slot,
      h("div.end", btn("Cancel", { kind: "g", onclick: () => done(null) }), main));
      d.appendChild(form);
      d.addEventListener("cancel", (e) => { e.preventDefault(); done(null); });
      document.body.appendChild(d);
      d.showModal();
      code.focus();
    });
  }

  function twoFactorCard(sec) {
    const slot = h("div.slot", { role: "status" }, flashFor("totp"));
    const tf = sec.two_factor || {};
    if (!tf.on) {
      const on = btn("Turn on two-factor", { onclick: () => act(on, slot, async () => {
        const got = await passwordDialog({
          title: "Turn on two-factor",
          body: "First, your password once more.",
          ok: "Continue",
        });
        if (!got) return;
        const begin = await totpBegin(got.password);
        const codes = await totpDialog(begin);
        if (codes) {
          await recoveryCodesDialog(codes);
          await refreshSecurity("totp", checkLine("ok", "Two-factor is on.", "Next time you sign in, Siftar asks for a code from the app."));
        }
      }) });
      return card("Two-factor sign-in",
        checkLine("warn", "Off.", "Signing in needs only your password."),
        h("p.note", "With two-factor on, signing in also asks for a 6-digit code from an authenticator app on your phone, or from a password manager."),
        h("div.head", on), slot);
    }
    const left = Number(sec.recovery_codes_left || 0);
    const off = btn("Turn off", { kind: "x", onclick: () => act(off, slot, async () => {
      const got = await passwordDialog({
        title: "Turn off two-factor?",
        body: "Signing in will need only your password. Your recovery codes stop working too.",
        ok: "Turn off", danger: true, needCode: true,
      });
      if (!got) return;
      await api("auth/totp/disable", got);
      await refreshSecurity("totp", checkLine("ok", "Two-factor is off.", ""));
    }) });
    const lastFactor = !(sec.passkeys || []).length;
    if (lastFactor) off.disabled = true;
    const regen = btn("New recovery codes", { kind: "g", onclick: () => act(regen, slot, async () => {
      const codes = await newRecoveryCodes();
      if (codes) {
        await recoveryCodesDialog(codes);
        await refreshSecurity("totp", checkLine("ok", "New recovery codes made.", "The old ones no longer work."));
      }
    }) });
    return card("Two-factor sign-in",
      checkLine("ok", "On.", tf.since ? `Since ${when(tf.since)}. Signing in asks for a code from your authenticator app.` : "Signing in asks for a code from your authenticator app."),
      checkLine(left <= 2 ? "warn" : "ok", `${num(left)} of 10 recovery codes left.`,
        left <= 2 ? "Make new ones soon, so you can still get in if you lose your phone." : "Each one works once if you lose your phone."),
      lastFactor ? h("p.note", "To turn it off, add a passkey first, so your account always has a second check.") : null,
      h("div.head", regen, off), slot);
  }

  // Asks for the password and a code, then returns the new codes, or null.
  async function newRecoveryCodes() {
    const got = await passwordDialog({
      title: "Make new recovery codes?",
      body: "Your old codes stop working as soon as the new ones are made.",
      ok: "Make codes", needCode: true,
    });
    if (!got) return null;
    const r = await api("auth/recovery-codes", got);
    return r.codes;
  }

  function passkeysCard(sec) {
    const slot = h("div.slot", { role: "status" }, flashFor("passkeys"));
    const keys = sec.passkeys || [];
    const supported = AUTH.passkeys && !!window.PublicKeyCredential;
    const addB = btn("Add a passkey", { onclick: () => act(addB, slot, async () => {
      const name = await nameDialog("", { add: true });
      if (name === null) return;
      const got = await passwordDialog({
        title: `Add "${name}"`,
        body: "Your password once more, then your device asks for your fingerprint, face or PIN.",
        ok: "Continue",
      });
      if (!got) return;
      try {
        await addPasskey(got.password, name);
      } catch (err) {
        if (err instanceof ApiError && err.code === "passkey_cancelled") return;
        throw err;
      }
      await refreshSecurity("passkeys", checkLine("ok", "Passkey added.", "You can sign in with it next time."));
    }) });
    if (!supported) addB.disabled = true;
    // The account always keeps a passkey or the app: the last one stays.
    const lastKey = keys.length === 1 && !(sec.two_factor || {}).on;
    const rows = keys.map((k) => {
      const rename = h("button.icon-btn.sm", { type: "button", "aria-label": `Rename ${k.name}`, title: "Rename",
        onclick: () => act(rename, slot, async () => {
          const name = await nameDialog(k.name);
          if (name === null || name === k.name) return;
          await api(`auth/passkey/${encodeURIComponent(k.id)}/rename`, { name });
          await refreshSecurity();
        }) }, icon("pencil"));
      const remove = h("button.icon-btn.sm", { type: "button", "aria-label": `Remove ${k.name}`,
        title: lastKey ? "Your only second check can't be removed" : "Remove", disabled: lastKey,
        onclick: () => act(remove, slot, async () => {
          const got = await passwordDialog({
            title: `Remove "${k.name}"?`,
            body: "That device won't be able to sign in with this passkey any more. You can still sign in with your password.",
            ok: "Remove", danger: true,
          });
          if (!got) return;
          await api(`auth/passkey/${encodeURIComponent(k.id)}/delete`, { password: got.password });
          await refreshSecurity();
        }) }, icon("trash"));
      return h("tr",
        h("td", h("b", k.name)),
        h("td", k.created_at ? when(k.created_at) : "–"),
        h("td", k.last_used ? when(k.last_used) : h("span.muted", "Never")),
        h("td.r", h("span.tags", rename, remove)));
    });
    return card("Passkeys",
      h("p.note", "A passkey lets you sign in with your fingerprint, face or device PIN instead of typing your password. It never leaves your device."),
      keys.length
        ? h("div.scroll", h("table",
          h("thead", h("tr", h("th", "Name"), h("th", "Added"), h("th", "Last used"), h("th.r", h("span.vh", "Actions")))),
          h("tbody", ...rows)))
        : h("p.say", "No passkeys yet."),
      lastKey ? h("p.note", "This is your only second check, so it can't be removed. Add another passkey or turn on two-factor first.") : null,
      supported ? null : h("p.note", "Passkeys work only when this page is on https, or opened at localhost on the server itself."),
      h("div.head", addB), slot);
  }

  // Asks for a passkey's new name. Resolves the name or null.
  function nameDialog(current, { add } = {}) {
    return new Promise((resolve) => {
      const d = h("dialog", { "aria-labelledby": "nm-t" });
      const done = (v) => { d.close(); d.remove(); resolve(v); };
      const input = h("input.in", { id: "nm-in", type: "text", maxlength: "64", required: true, value: current || "My passkey", autocomplete: "off" });
      const form = h("form", {
        onsubmit: (e) => { e.preventDefault(); const v = input.value.trim(); if (v) done(v); },
      },
      h("h2", { id: "nm-t" }, add ? "Name this passkey" : "Rename passkey"),
      h("label.f", { for: "nm-in" }, "Name", input),
      h("p.note", "So you can tell your passkeys apart, for example \u201cLaptop\u201d or \u201cPhone\u201d."),
      h("div.end", btn("Cancel", { kind: "g", onclick: () => done(null) }), h("button.btn", { type: "submit" }, "Save")));
      d.appendChild(form);
      d.addEventListener("cancel", (e) => { e.preventDefault(); done(null); });
      document.body.appendChild(d);
      d.showModal();
      input.select();
    });
  }

  function sessionsCard(sec) {
    const slot = h("div.slot", { role: "status" }, flashFor("sessions"));
    const s = sec.sessions || {};
    const others = Number(s.others || 0);
    const out = btn("Sign out other browsers", { kind: "g", onclick: () => act(out, slot, async () => {
      const got = await passwordDialog({
        title: "Sign out everywhere else?",
        body: `${num(others)} other ${others === 1 ? "browser" : "browsers"} will have to sign in again. This one stays signed in.`,
        ok: "Sign out others",
      });
      if (!got) return;
      const r = await api("auth/sessions/revoke", { password: got.password });
      await refreshSecurity("sessions", checkLine("ok", `${num(r.signed_out)} signed out.`, ""));
    }) });
    if (!others) out.disabled = true;
    return card("Where you're signed in",
      checkLine("ok", "This browser.", s.this_since ? `Signed in ${when(s.this_since)}.` : ""),
      others
        ? checkLine("warn", `${num(others)} other ${others === 1 ? "browser" : "browsers"}.`, s.others_last_seen ? `Last used ${when(s.others_last_seen)}.` : "")
        : checkLine("ok", "No other browsers.", ""),
      h("p.note", "If you don't recognise a sign-in, sign out the others and change your password."),
      h("div.head", out), slot);
  }

  let securityEl = null;

  // A result line for one card that survives the redraw after a change.
  let secFlash = null;
  function flashFor(key) {
    if (!secFlash || secFlash[0] !== key) return null;
    const line = secFlash[1];
    secFlash = null;
    return line;
  }

  async function refreshSecurity(key, line) {
    secFlash = key ? [key, line] : null;
    if (!securityEl) return;
    const [sec, mail] = await Promise.all([api("auth/security"), api("auth/mail")]);
    securityEl.replaceChildren(passwordCard(sec), emailCard(mail), twoFactorCard(sec), passkeysCard(sec), sessionsCard(sec),
      h("p.note", "Locked out? On the server, siftar auth reset clears the account and brings back first-run setup. Your rules, jobs and history are kept."));
    secFlash = null;
  }

  async function securitySection() {
    securityEl = h("div.sec");
    await refreshSecurity();
    return [securityEl];
  }

  // ------------------------------------------------- settings: notifications
  //
  // Email, a webhook or push, when something waits for you. Where each one
  // sends is set in Siftar's settings file and secrets folder; this page
  // never sees an address, URL or token, only whether it is set up. Turning
  // one on needs a test that arrived (the dry run).

  const NOTIFY_NAMES = { email: "Email", webhook: "Webhook", push: "Push (ntfy)" };
  const NOTIFY_HOW = {
    email: "Messages go to the address in Settings > Security, through the [mail] settings.",
    webhook: "A JSON message is posted to your URL, for home automation or chat bots.",
    push: "A short message is posted to an ntfy-compatible topic URL, for your phone.",
  };
  const NOTIFY_SETUP = {
    email: "Add a [mail] section to Siftar's settings file and an address in Settings > Security (see the install guide).",
    webhook: "Put the URL in its own file in the secrets folder, mount that one file into the web service, and set webhook_url_file in [notify] (see the install guide).",
    push: "Put the topic URL in its own file in the secrets folder, mount that one file into the web service, and set push_url_file in [notify] (see the install guide).",
  };
  const NOTIFY_FAILS = {
    no_email: "There's no address in Settings > Security yet.",
    secret_missing: "Siftar couldn't read the file with the address. Check that it is mounted into the web service and readable only by user 1000.",
    url_policy: "That address isn't allowed. Use https, or plain http only on your home network.",
    mail_failed: "The mail server didn't take the message. Check the [mail] settings.",
    redirect: "The address answered with a redirect. Use the final address; Siftar doesn't follow redirects.",
    http_4xx: "The address refused the message. Check the URL and token.",
    http_5xx: "The address answered with an error. Try again in a minute.",
    timeout: "The address didn't answer in time.",
    network: "Siftar couldn't reach the address.",
    not_set_up: "It isn't set up in the settings file.",
  };
  const NOTIFY_KINDS = { needs_you: "Needs you", reminder: "Reminder", resolved: "All clear", test: "Test" };

  let notifyEl = null;
  let notifyFlash = null;

  function notifyCard(n, c) {
    const slot = h("div.slot", { role: "status" }, notifyFlash && notifyFlash[0] === c.channel ? notifyFlash[1] : null);
    const name = NOTIFY_NAMES[c.channel];
    const st = c.state;
    const pills = [st === "on" ? pill("On", "ok") : st === "needs_test" ? pill("Needs a new test", "warn") : st === "off" ? pill("Off") : pill("Not set up")];
    if (c.signed) pills.push(pill("Signed"));
    if (c.token) pills.push(pill("Token"));
    const parts = [h("h2", name, " ", ...pills), h("p.say", NOTIFY_HOW[c.channel])];
    if (st === "not_set_up") {
      parts.push(h("p.note", NOTIFY_SETUP[c.channel]));
      return h("section.card", ...parts);
    }
    if (st === "needs_test") parts.push(checkLine("warn", "Where it sends has changed", "Nothing is sent until you test it and turn it on again."));
    const lt = c.last_test;
    if (lt) parts.push(lt.ok
      ? checkLine("ok", "Last test arrived", when(lt.at))
      : checkLine("err", `Last test failed, ${when(lt.at)}`, NOTIFY_FAILS[lt.code] || "It didn't arrive."));
    const test = btn("Send test", { kind: "g", onclick: () => act(test, slot, async () => {
      const r = await api(`notify/${c.channel}/test`, {});
      await refreshNotify(c.channel, r.ok
        ? checkLine("ok", "Test sent.", st === "on" ? "Check that it arrived." : "If it arrived, turn it on.")
        : checkLine("err", "The test didn't arrive.", NOTIFY_FAILS[r.code] || ""));
    }) });
    const on = st === "on";
    const toggle = btn(on ? "Turn off" : "Turn on", { kind: on ? "g" : undefined, onclick: () => act(toggle, slot, async () => {
      await api(`notify/${c.channel}`, { on: !on });
      await refreshNotify(c.channel, checkLine("ok", on ? `${name} is off.` : `${name} is on.`, on ? "" : "Siftar tells you here when something waits for you."));
    }) });
    parts.push(h("div.head", test, toggle), slot);
    return h("section.card", ...parts);
  }

  function notifyHistory(n) {
    const out = [];
    if (n.changes.length) {
      out.push(h("section.card", h("h2", "Changes"), h("div.scroll", h("table",
        h("thead", h("tr", h("th", "When"), h("th", "What"), h("th.r", h("span", "Undo")))),
        h("tbody", ...n.changes.map((x) => {
          const slot = h("span");
          const b = x.undone ? h("span.note", "Undone") : btn("Undo", { kind: "g", onclick: () => act(b, slot, async () => {
            await api(`notify/changes/${x.id}/undo`, {});
            await refreshNotify(null);
          }) });
          return h("tr", h("td", when(x.at)),
            h("td", `${NOTIFY_NAMES[x.channel]} ${x.on ? "on" : "off"}${x.kind === "undo" ? " (undo)" : ""}`),
            h("td.r", b, slot));
        }))))));
    }
    if (n.sends.length) {
      out.push(h("section.card", h("h2", "Sent"), h("div.scroll", h("table",
        h("thead", h("tr", h("th", "When"), h("th", "Where"), h("th", "What"), h("th", "Result"))),
        h("tbody", ...n.sends.map((x) => h("tr", h("td", when(x.at)), h("td", NOTIFY_NAMES[x.channel]),
          h("td", NOTIFY_KINDS[x.kind] || words(x.kind)),
          h("td", x.ok ? pill("Sent", "ok") : h("span", { title: NOTIFY_FAILS[x.code] || "" }, pill("Failed", "err")))))))),
        h("p.note", "Messages hold counts and a link to this page only, never names of photos, tags, servers or models.")));
    }
    return out;
  }

  async function refreshNotify(key, line) {
    notifyFlash = key ? [key, line] : null;
    if (!notifyEl) return;
    const n = await api("notify");
    const waiting = n.preview.length
      ? n.preview.map((x) => checkLine("warn", x))
      : [checkLine("ok", "Nothing is waiting for you.")];
    notifyEl.replaceChildren(
      card("Waiting for you now", ...waiting,
        h("p.note", `A message goes out when something new waits, at most every ${num(n.min_gap_minutes)} minutes and ${num(n.max_per_day)} a day; more news in between is added to the next one.${n.remind_hours ? ` Still waiting after ${num(n.remind_hours)} hours: a reminder.` : ""} When it's sorted, you get an all-clear.`),
        n.public_url_set ? null : checkLine("warn", "Siftar's web address isn't set", "Messages can't link to this page until [api] public_url is set in the settings file.")),
      ...n.channels.map((c) => notifyCard(n, c)),
      ...notifyHistory(n));
    notifyFlash = null;
  }

  async function notifySection() {
    notifyEl = h("div.sec");
    await refreshNotify(null);
    return [notifyEl];
  }

  const SETTINGS_SECTIONS = [
    ["general", "General", generalSection],
    ["servers", "Immich servers", (q) => serversSection(q)],
    ["notifications", "Notifications", notifySection],
    ["security", "Security", securitySection],
  ];

  // "#/settings/servers?first=1" -> ["servers", URLSearchParams("first=1")]
  function settingsRoute(arg) {
    const [key, query] = String(arg || "").split("?");
    return [key || "general", new URLSearchParams(query || "")];
  }

  SCREENS.settings = async (arg) => {
    const [key, query] = settingsRoute(arg);
    const sec = SETTINGS_SECTIONS.find((s) => s[0] === key) || SETTINGS_SECTIONS[0];
    const tabs = h("nav.tabs", { "aria-label": "Settings sections" },
      ...SETTINGS_SECTIONS.map(([k, label]) => h("a", {
        href: k === "general" ? "#/settings" : `#/settings/${k}`,
        class: k === sec[0] ? "cur" : null,
        "aria-current": k === sec[0] ? "page" : null,
      }, label)));
    return [head("Settings"), tabs, ...await sec[2](query)];
  };

  // ---------------------------------------------------------------- start

  function stopPolling() {
    if (S.timer) clearTimeout(S.timer);
    S.timer = null;
    mainEl = null;
  }

  // The quiet refresh: every 5 seconds, or every 2 while a job runs or
  // waits, once the refresh before it is done.
  async function tick() {
    const mine = S.timer;
    const busy = S.acting > 0 && Date.now() - S.actingAt < ACT_MAX_MS;
    if (!document.hidden && !busy && !S.pressed && Date.now() >= S.holdUntil) {
      try { await refresh(); } catch { /* the next tick tries again */ }
    }
    if (S.timer === mine && mainEl) nextTick();
  }

  function nextTick() {
    const n = S.status?.jobs || {};
    if (S.timer) clearTimeout(S.timer);
    S.timer = setTimeout(tick, n.running || n.pending ? POLL_BUSY_MS : POLL_MS);
  }

  function start() {
    buildShell();
    paintShell();
    render(true);
    S.seenAt = Date.now();
    nextTick();
  }

  // Coming back to the tab shows how things are now, not a few seconds ago.
  document.addEventListener("visibilitychange", () => {
    if (document.hidden || !S.timer) return;
    clearTimeout(S.timer);
    tick();
  });

  document.addEventListener("pointerdown", () => { S.pressed = true; });
  for (const ev of ["pointerup", "pointercancel"]) {
    // After the click that follows it.
    document.addEventListener(ev, () => { setTimeout(() => { S.pressed = false; }, 0); });
  }

  window.addEventListener("hashchange", () => {
    if (location.hash.startsWith("#/reset/")) {
      boot();
      return;
    }
    // /link is only for the page an AI app opens (see api/oauth.py).
    if (location.pathname.endsWith("/link") && page() !== "link") {
      location.replace(`./${location.hash}`);
      return;
    }
    if (!mainEl) return;
    paintShell();
    render(true);
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && sideEl) drawer(false);
  });

  // Pages in files of their own (loaded before this one) add themselves here.
  for (const add_ of window.siftarPages || []) {
    add_({ h, icon, btn, linkBtn, pill, card, head, bar, busyBar, num, when, span, swap, api, act, confirmDialog, switchBox, errorLine, instanceId, immichUrl, render, move, passwordDialog, checkLine, steadyHead, jobs, jobList, refresh, runCheck, CHECK_FAILS, SCREENS, SETTINGS_SECTIONS, S });
  }

  applyTheme();
  boot();
})();
