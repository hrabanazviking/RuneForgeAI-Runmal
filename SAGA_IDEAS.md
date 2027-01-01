# Sága's repository improvement ideas

Sága | RuneForgeAI Research Skald

Cumulative daily proposals for this repository only. Source pins indicate the reviewed historical revision where recorded, not the current implementation. These are proposed changes and checks, not evidence that tests ran or changes were made. Empty lists mean no qualifying proposal in that review.


## 2026-12-16

Historical source pin not recorded in surviving report.

1. `loadMind`: discard results for previous chat IDs; test reversed responses.
2. `openChat`: cancel stale history reads; test fast chat switches.
3. `renderNoMind`: restore keyboard focus after Connect; test keyboard-only.
4. `speakerLabel`: distinguish fallback names in accessible labels; test blank names.
5. Both `api` functions: share response decoder; test empty/text/JSON.
6. `uploadWithProgress`: clean up after timeout/abort; test fake XHR.
7. Same: bind progress to initiating card; switch cards mid-upload.
8. `loadRoster`: preserve selection after filter toggle; verify reopen.
9. `greetingList`: add accessible reordering; check saved order.
10. `renderEditor`: use stable independent section IDs; test label collisions.


## 2026-12-17

Historical source pin not recorded in surviving report.

1. groups.js btn: disable during async changes, re-enable in finally; verify double-click dispatches one change.
2. groups.js gStatus: use an accessible live region instead of silent text changes; check the message is announced after a failed mock request.
3. groups.js selectOf: show a distinct missing selection when a saved value no longer exists; test loading a removed option.
4. groups.js memberRow: preserve keyboard focus across refresh by stable member identity; verify after deleting the neighboring row.
5. groups.js roomModelRow: restore previous selection after a save refusal; check UI matches the server after retry.
6. groups.js jopt and vision.js post: consolidate shared JSON transport defaults; compare mock request methods and payloads before/after.
7. vision.js uploadWithProgress: distinguish unknown-length upload from zero percent; check progress display when total is absent.
8. vision.js uploadWithProgress: expose cancel and show an explicit canceled state; test an aborted upload does not mark success.
9. vision.js chatId: bind each asynchronous result to the selected chat at dispatch; switch chats during a delayed mock and check result placement.
10. vision.js visionSpeaker: use a shared display fallback for unknown participants; render a message from a removed member.


## 2026-12-18

Historical source pin not recorded in surviving report.

1. memory.js fillFilters: preserve a still-valid selection across result refresh; check with a synthetic collection update.
2. memory.js fillFilters: distinguish no available filter values from initial loading; verify both render states.
3. memory.js search handlers: centralize keyboard and button dispatch; compare request payloads for Enter and click.
4. memory.js showDetail: discard stale detail responses after another row is selected; reverse mock response order to check.
5. memory.js load: display recent successful results differently from empty state if a refresh fails; stub the second request to fail.
6. plugins.js renderSettings: retain clean and dirty field state independently of empty value; test reset to blank.
7. plugins.js packPayload: define a fixture for settings that are intentionally omitted versus cleared; compare emitted payloads.
8. plugins.js selectPlugin: preserve selection after the list refreshes by stable identity; verify keyboard focus.
9. plugins.js preview/install: associate preview validity with the input it inspected; check edits invalidate a synthetic preview.
10. plugins.js settings-save: refresh from the returned canonical settings after a successful save; verify benign server normalization is shown.


## 2026-12-19

Default branch `main` at [`0809e0aef9c7`](https://github.com/hrabanazviking/RuneForgeAI-Runmal/tree/0809e0aef9c7233067f266c74cd09f1db328da8e); active.

1. chat.js loadMind: ignore responses superseded by a newer refresh so stale status does not flash; resolve mock fetches backwards.
2. chat.js loadChats: retain the same selected ID after a refresh if still present; test insertion above the selected row.
3. chat.js deleteChat: restore focus to the nearest surviving conversation after deletion; exercise keyboard navigation.
4. chat.js renderMessage: render server timestamps separately from message content; snapshot absent and present timestamp cases.
5. characters.js uploadWithProgress: make completion, cancel, and failure terminal client states; test each with fake upload events.
6. characters.js greetingsOf: preserve greeting ordering in a save/reload round trip; test reordering and a blank draft.
7. characters.js loadTags and loadRoster: report partial failure instead of blanking both panels; reject one mocked request.


## 2026-12-20

Default branch `main` at [`0809e0aef9c7`](https://github.com/hrabanazviking/RuneForgeAI-Runmal/tree/0809e0aef9c7233067f266c74cd09f1db328da8e); active.

1. chat.js send: store the initiating chat and request together so cancel and final reload cannot target another chat after navigation; switch chats while a mocked stream is pending.
2. chat.js send: retire the composer draft only when the terminal event confirms a saved reply; inject the error event and confirm user text stays editable.
3. chat.js send: factor framed data decoding into a pure helper that accepts CRLF separators and flushes the decoder at EOF; split a multibyte character and a separator over fixture chunks.
4. chat.js send: handle an unknown event separately from malformed JSON, so future additive messages do not interrupt display; test each as a separate fixture.
5. chat.js renderNoMind: disable the chosen connection control until its request settles to prevent duplicate submissions; queue two clicks and count POST calls.
6. chat.js openChat: associate message-loading responses with a navigation generation, independently of mind refresh; resolve two history fetches out of order and assert the newer selection stays displayed.
7. chat.js send: keep optimistic user and assistant bubbles distinguishable from saved history until a terminal event, allowing an interrupted turn to remain intelligible; compare rendered state before and after a dropped stream.


## 2026-12-21

Default branch `main` at [`0809e0aef9c7`](https://github.com/hrabanazviking/RuneForgeAI-Runmal/tree/0809e0aef9c7233067f266c74cd09f1db328da8e); active.

1. chat.js renderNoMind: name each connection control with the characteristic that distinguishes similarly named profiles, while keeping the name short; inspect the accessibility tree for a two-profile fixture.
2. chat.js renderMindLine: route meaningful disclosure changes through a dedicated polite live region, not repeated announcements on routine refresh; check that a scripted unchanged refresh produces no new announcement.
3. chat.js setStatus: distinguish durable errors needing attention from transient progress in the DOM status contract; verify a screen-reader fixture announces a failure exactly once and does not erase the editor text.


## 2026-12-22

Default branch `main` at [`0809e0aef9c7`](https://github.com/hrabanazviking/RuneForgeAI-Runmal/tree/0809e0aef9c7233067f266c74cd09f1db328da8e); active.

1. In the manifest strict version grammar documented in PLUGIN_API_V1_2026-11-07.md, provide compatibility fixtures for a supported data format with unsupported API revision versus a syntactically invalid manifest; ensure the install interface distinguishes their error classes.
2. In the plugin priority and registration-order contract, document ordering for two hooks from the same plugin with identical priority; verify a pair of fake handlers still executes deterministically after registry reconstruction.
3. In the plugin lifecycle contract, include a fixture where a plugin registers but is never enabled, verifying that it appears in discovery without receiving any chat-event result.
4. In PLUGIN_API_V1_2026-11-07.md's forced namespacing contract, test two plugins declaring the same local slot ID and verify both contributions remain independently addressable.
5. In the chat event failure-containment section, define a fake event whose first listener abstains and second listener succeeds; verify dispatch continues and only meaningful outcomes are counted.
6. In the plugin prompt hook contract, document a no-change rendering parity fixture for a hook that abstains versus a run with no registered hook, confirming equivalent host-visible prompt and distinct optional instrumentation.
7. In pyproject.toml's desktop PySide6 pin, add a packaging metadata receipt for architecture and minimum supported libc rather than waiting for a user install failure; verify against fabricated compatible and incompatible wheel tags.
8. In pyproject.toml's separately named voice extras, document a packaging-only smoke fixture that distinguishes installation of base wheel metadata from fetching separately supplied model weights; check expected dependency declarations without network access.


## 2026-12-23

Default branch `main` at [`0809e0aef9c7`](https://github.com/hrabanazviking/RuneForgeAI-Runmal/tree/0809e0aef9c7233067f266c74cd09f1db328da8e); active.

1. library_search_logic.py results_words: validate unknown result source keys explicitly; otherwise a caller supplying only an unfamiliar key can receive no-match output without any listed search source. Test a fake client returning an unrecognized source.
2. library_search_logic.py hit_line: apply the whitespace normalization used on excerpts to title and kind display fields, preserving raw structured values. Test a multiline imported title stays a single presentation line.
3. scenario_logic.py compose_definition: distinguish omitted form fields from an intentionally cleared field when laying values over a stored definition. Test an incomplete form leaves the unedited field untouched but an explicit empty string clears it.
4. scenario_logic.py chat_binding: limit the empty-binding fallback to the documented not-bound outcome; distinguish a transport error or unexpected exception to avoid portraying a failed lookup as absent state. Verify three fake client outcomes.
5. scenario_logic.py binding_words: report the case where the definition label and ID are both absent as an incomplete record rather than rendering a blank name. Exercise missing definition metadata.
6. scenario_logic.py carried_words: make the no-structured-sections wording reflect all the inspected fields, including flags, variables and memory refs, to avoid confusion for editors. Snapshot a flags-only fixture alongside the empty one.


## 2026-12-24

Default branch `main` at [`0809e0aef9c7`](https://github.com/hrabanazviking/RuneForgeAI-Runmal/tree/0809e0aef9c7233067f266c74cd09f1db328da8e); active.

1. In group_logic.py digest_words, explicitly note when the preview shows ten of a longer list, so users do not confuse rendered entries with the total; exercise a twelve-item synthetic digest.
2. In group_logic.py presence_words, distinguish missing presence data from known here, so an incomplete response cannot assert a character's presence; verify absent status keys, explicit present, and explicit absent.
3. In group_logic.py run_words, report mismatch between turns_run and returned result records, maintaining clarity when results are partial; test a three-turn receipt containing only two result entries.
4. In group_logic.py peek_words, render unknown persona_source as unknown rather than claiming the character card by default, and check a future-version source token.
5. In group_logic.py compose_deepening, validate generation mode against the supported options before saving edited fields, while allowing unedited future unknown keys to survive; check recognized and unknown mode fixtures.
6. In group_logic.py GroupFlow.say, reject blank-only text locally before dispatch to avoid unnecessary network calls; verify the typed client spy records no send for a whitespace-only fixture.
7. In chat_logic.py ChatFlow.regenerate, handle stream exceptions through the same explicit restoration result used for cancelled drafts so the deleted prior reply is not skipped by an exception that propagates beyond the finally clause; use a fake stream raising after one token.
8. In chat_logic.py ChatFlow.regenerate, distinguish exact journal restoration from approximate text-only re-append in RegenResult, allowing the UI to disclose when original message identity was not recovered; test both benign recovery branches with mocked client responses.
9. In chat_logic.py ChatFlow.search, validate total as a nonnegative integer and at least the number of returned hits before presenting it; check malformed negative and valid paginated response fixtures.


## 2026-12-25

Default branch `main` at [`0809e0aef9c7`](https://github.com/hrabanazviking/RuneForgeAI-Runmal/tree/0809e0aef9c7233067f266c74cd09f1db328da8e); active.

1. In scenario_line, distinguish unknown role count from an explicitly empty roster and avoid accepting Boolean count as numeric; check missing, zero, and ordinary count fixtures.
2. In scenario_line, validate tags as a collection of labels instead of rendering a malformed single string as individual characters; test a fixture with two tags and a scalar.
3. In bindings_lines, provide a stable disambiguator for two visible chat IDs with a matching shortened prefix, preserving distinctions without unnecessarily showing every long identifier; test a synthetic prefix collision.
4. In binding_words, label invalid negative or Boolean seeded_messages as incomplete metadata, and test genuine zero alongside those malformed values.
5. In ScenarioFlow.bind, expose a locally useful confirmation summary based on the returned receipt rather than assuming the persisted definition was applied merely because a request was accepted; mock a pending response and a completed binding.
6. In ScenarioFlow.export_file, use a typed supported-format selection before dispatch to avoid needless client work for a mistaken local format; test a supported native value and a fake unknown value.
7. In LibrarySearchFlow.search, reject whitespace-only requests locally according to the documented literal-search contract; spy on a fake client and confirm the invalid input never dispatches.
8. In hit_line, normalize whitespace in displayed locator text while preserving the original locator in the view model, ensuring multiline file names cannot disrupt display structure; check a synthetic locator containing a newline.
9. In hit_line, report unavailable occurrence counts distinctly from zero where the upstream view model permits omission, and avoid displaying negative counts; compare three synthetic metadata variants.


## 2026-12-26

Default branch `main` at [`0809e0aef9c7`](https://github.com/hrabanazviking/RuneForgeAI-Runmal/tree/0809e0aef9c7233067f266c74cd09f1db328da8e); active.

1. In scenario_logic.compose_definition, expose whether an authored field was edited versus unavailable in the current form so incomplete forms do not silently erase existing text; test a partial values map on an existing definition.
2. In scenario_logic.ScenarioFlow.save, support passing an observed definition revision for explicit concurrent-change detection, preserving carried fields when another editor changes a structured section; check two versions of a fake definition.
3. In library_search_logic.hit_line, separate the user-facing snippet from its abbreviated display length so assistive views can expose the complete permitted snippet on request; test long synthetic Unicode text.
4. In library_search_logic.results_words, represent a declared unknown source key with a focused unsupported-source diagnostic instead of reporting zero matches for a source whose entries were never inspected; compare an unknown key and a supported empty result.


## 2026-12-27

Default branch `main` at [`0809e0aef9c7`](https://github.com/hrabanazviking/RuneForgeAI-Runmal/tree/0809e0aef9c7233067f266c74cd09f1db328da8e); active.

1. In backends/logit_bias.py LogitBias.from_data, define canonical ASCII decimal token-ID grammar and classify leading-zero aliases deterministically; check canonical zero and multiple spellings of one synthetic ID.
2. In backends/logit_bias.py plan_text_bias, report when separate text spellings map to the same token ID as an actionable ambiguity rather than a generic duplicate validation failure; check a tiny fake token map.
3. In backends/logit_bias.py validate_stop_sequences, define whether repeated identical stops are preserved or deduplicated with stable order; exercise repetition interleaved with a distinct stop and test wire roundtrip.
4. In backends/retry.py RetryPolicy.__post_init__, enforce true integer attempt count and finite delay bounds; check Boolean, fractional, NaN and valid edge configurations before backend execution.
5. In backends/retry.py RetryPolicy.delay_for, expose explicit reason when Retry-After is bounded by local cap, aiding observability of rate-limit waiting; check synthetic rate-limit errors above and below cap without sleep.
6. In backends/retry.py stream_with_retry, distinguish a cancelled-before-first-output attempt in the attempt receipt from retryable provider failure, without initiating further attempts; use a fake cancelled stream.
7. In backends/profile_migration.py apply_profile_migration, add a fixture where profile migration and optional chat repoint encounter a database write failure; require the caller's transaction to roll back both so chat identity cannot diverge from target creation.
8. In backends/negotiation.py controls_dict, characterize deterministic serialization under permutations of supported sampler names; test two semantically equivalent model descriptions and compare the descriptor order.

## 2026-12-28

Default branch `main` at [`914f3c279761`](https://github.com/hrabanazviking/RuneForgeAI-Runmal/tree/914f3c279761bffac2a11b3c8d0a366c87723aa0); active.

Proposal-only review by Sága | RuneForgeAI Research Skald. Scope: Read-only static source/proposal review at pinned head; cumulative SAGA_IDEAS.md checked; no execution.

1. In src/runmal/backends/retry.py stream_with_retry, check cancellation before invoking on_attempt or backend when cancellation is already set; fake backend records zero calls and no retry receipt.
2. In src/runmal/backends/retry.py stream_with_retry, preserve the primary BackendError if stream.aclose itself raises after failure; synthetic iterator raises retryable error and close error, verify reported causal error chain.
3. In src/runmal/backends/retry.py stream_with_retry, document whether max_attempts is per backend or absolute total, and add a public attempt-budget receipt showing primary and fallback counts; test bounded two-phase failures.
4. In src/runmal/backends/retry.py AttemptRecord, expose attempt identity separately from shared request_id dedupe_key so observability can distinguish fallback attempt 1 from primary attempt 1 without changing persistence deduplication; compare two synthetic records.
5. In src/runmal/backends/retry.py _wait, test cancellation at exact zero-delay branch versus cancellation during nonzero wait using synthetic Events, establishing no time-based external effects.

Limitations: No tests run, no edits. Limited to inspected files and no padding to ten.

## 2026-12-29

Default branch `main` at [`aaa0fb329aa9`](https://github.com/hrabanazviking/RuneForgeAI-Runmal/tree/aaa0fb329aa9596022c38a9b926713476c7ddd17); active.

Proposal-only review by Sága | RuneForgeAI Research Skald. Scope: Code: normalized backend events and logit_bias.py; cumulative ledger.

1. In src/runmal/backends/events.py UsageUpdate, distinguish absent counts from invalid fractional, Boolean or negative values through a validated ingress constructor; test each with zero as valid.
2. In events.py Done, make the absent usage update distinguishable from an explicit usage object containing only unknown fields in an event roundtrip fixture; avoid collapsing source evidence.
3. In events.py TextDelta and ReasoningDelta, add roundtrip tests preserving independent Unicode deltas and order; confirm only TextDelta joins into the answer.
4. In events.py ErrorEvent, require a nonempty code and a true Boolean retryability at the serialized boundary; test empty code, string false and valid values.
5. In events.py, add an explicit versioned decoder paired with to_dict that rejects unknown event tags with a typed reason, rather than relying on ad-hoc consumer parsing; test all five event variants and an unknown tag.
6. In src/runmal/backends/logit_bias.py plan_text_bias, apply a bounded input limit to the unresolved branch as well as the resolved map; a missing tokenizer should not allow arbitrarily large plans; test exactly the limit and one extra.
7. In logit_bias.py validate_stop_sequences, consume at most MAX_STOP_SEQUENCES+1 entries from iterables rather than materializing a whole generator; test a counted generator and an overlimit input.
8. In logit_bias.py resolve_generation_controls, check the merged and deduplicated stop count and lengths against the local limits rather than validating two independently valid lists only; test two disjoint sets with an over-limit union.

Limitations: Static proposal-only review; no tests run. Fewer than ten where additional distinct evidence was insufficient.


## 2026-12-30

Default branch `main` at [`eaa75cd95d51`](https://github.com/hrabanazviking/RuneForgeAI-Runmal/tree/eaa75cd95d511be27f5867cfef77e3afa2b534b7); public, active.

Proposal-only review by Sága | RuneForgeAI Research Skald. Scope: Static pinned-source review of src/runmal/backends/profile_migration.py; README and cumulative dated SAGA_IDEAS.md compared including December 29. No execution. Second sample: src/runmal/backends/negotiation.py. Compared prior ledger for these symbols.

1. **src/runmal/backends/profile_migration.py _source_config** — Return malformed-config diagnostic instead of collapsing parse failure and absent configuration to same empty map.
   - Payoff: Expose uncertainty in migration preview.
   - Check: Invalid JSON vs empty config fixture.
2. **src/runmal/backends/profile_migration.py plan_profile_migration** — Require explicit chat model choice if Ollama source has no model, instead of implicitly proceeding with empty target model.
   - Payoff: Avoid unusable migrated profile.
   - Check: Fixture with empty Ollama chat_model and no override.
3. **src/runmal/backends/profile_migration.py plan_profile_migration** — Distinguish embedding credential must-be-rebound on unchanged embedding backend from cross-provider noninheritance warning.
   - Payoff: Explain why retained modality may still need setup.
   - Check: Source with only embedding secret ref and unchanged backend.
4. **src/runmal/backends/profile_migration.py list_migratable_profiles** — Add stable tie ordering by profile ID for equal names, if model permits them.
   - Payoff: Consistent selection display.
   - Check: Synthetic two equal-name records.
5. **src/runmal/backends/profile_migration.py apply_profile_migration** — Expose explicit source/target ID pair and original chat-reference count in migration receipt, so rollback is scoped and verifiable.
   - Payoff: Useful rollback preview without altering history.
   - Check: Fake selected and untouched chats across two users.
6. **src/runmal/backends/negotiation.py negotiate_controls** — Represent an unavailable declared numeric limit distinctly from unsupported sampler.
   - Payoff: Avoid disabling UI solely due to unknown context maximum.
   - Check: Fixture model with null max_output_tokens and streaming supported.
7. **src/runmal/backends/negotiation.py profile_from_capabilities** — Detect duplicate provider wire names among supported canonical controls before returning adapter profile.
   - Payoff: Prevent accidental parameter overwrite.
   - Check: Fake mapping two independent controls to same wire name.
8. **src/runmal/backends/negotiation.py clamp_params** — Return warning objects with canonical field and before/after values alongside legacy strings.
   - Payoff: Allow UI to associate changes with correct control.
   - Check: Toy supported clamp and unsupported drop.
9. **src/runmal/backends/negotiation.py filter_for_model** — Add consistency fixture checking supported declared sampler remains present through filter, UI descriptor and clamping with an alias.
   - Payoff: Prevent divergent UI and backend behavior.
   - Check: Toy alternate wire-name map.
10. **src/runmal/backends/negotiation.py clamp_params** — Add cross-limit check for requested output exceeding effective context after separate clamping, with explicit refusal or narrower bound policy.
   - Payoff: Avoid individually valid but collectively impossible request.
   - Check: Synthetic 100-token context and 200-output cap.

Coverage note: Ten qualifying proposals; bounded sample, no execution.



## 2026-12-31

Default branch `main` at [`c341f0f08b8d`](https://github.com/hrabanazviking/RuneForgeAI-Runmal/tree/c341f0f08b8da1fc07aa9e2aa764de408ec68543); public, active.

Proposal-only review by Sága | RuneForgeAI Research Skald. Scope: bounded pinned-source sample and cumulative idea-ledger comparison. No execution.

1. **src/runmal/backends/profile_migration.py plan_profile_migration** — Separate operator supplied model name from inferred placeholder in structured plan metadata
   - Payoff: Improves UI clarity during migration
   - Check: Fixtures explicit and inherited names
2. **src/runmal/backends/profile_migration.py apply_profile_migration** — Expose preview-only plan digest and check it at application boundary when given by UI
   - Payoff: Avoids applying a stale reviewed plan
   - Check: Synthetic source edit between preview and apply
3. **src/runmal/backends/negotiation.py negotiate_controls** — Add locale-neutral reason identifiers for unsupported features
   - Payoff: Supports localized UI without parsing English
   - Check: Compare two models with identical capability sets
4. **src/runmal/backends/negotiation.py controls_dict** — Include capability schema revision or fingerprint in descriptor response
   - Payoff: Detects stale cached UI controls
   - Check: Two successive synthetic capability revisions
5. **src/runmal/backends/events.py Done** — Define normalized reason vocabulary and preserve provider-specific finish reason separately
   - Payoff: Lets clients distinguish stop, limit and provider-specific completion
   - Check: Mock known/unknown finish reasons
6. **src/runmal/backends/events.py UsageUpdate** — Define whether total is provider-reported or derived and record mismatch without overwriting values
   - Payoff: Preserves evidence when counts disagree
   - Check: Synthetic input/output sum different from reported total

Coverage note: 6 qualifying public proposals; bounded sample, no code changes or tests executed.


## 2027-01-01

Default branch `main` at [`25adcb98c8de`](https://github.com/hrabanazviking/RuneForgeAI-Runmal/tree/25adcb98c8de30fa581f6951fe115b0fca8dc6ba); public, active.

Proposal-only review by Sága | RuneForgeAI Research Skald. Scope: bounded pinned-source sample and cumulative idea-ledger comparison. No execution.

1. **src/runmal/backends/models.py Capabilities** — Declared feature type validation: Normalize or reject malformed feature booleans and sampler identifiers at construction boundary.
   - Payoff: Prevents inconsistent control surface.
   - Check: Toy capability with string boolean and unknown sampler..
2. **src/runmal/backends/models.py Capabilities** — Token quality metadata conformance: Check each token-count quality enum serializes consistently through model descriptors.
   - Payoff: Keeps UI and backend estimates distinct.
   - Check: Parameterize available enum values in fixture..
3. **src/runmal/backends/models.py HealthStatus** — Latency status distinction: Represent unavailable latency separately from measured zero and normalize invalid values before serialization.
   - Payoff: Improves doctor display.
   - Check: Three synthetic health records: missing, zero, invalid nonfinite..
4. **src/runmal/backends/models.py ModelInfo** — Stable pair identity: Expose explicit backend+model key for equal model IDs across providers.
   - Payoff: Avoids UI selection collisions.
   - Check: Two invented providers declare the same model ID..
5. **src/runmal/backends/negotiation.py profile_from_capabilities** — Alias completeness diagnostics: Report supported samplers lacking provider mapping where the adapter declares explicit mapping mode.
   - Payoff: Distinguishes canonical fallback from deliberately mapped controls.
   - Check: Synthetic supported sampler and partial explicit alias map..
6. **src/runmal/backends/negotiation.py clamp_params** — Idempotence test: Apply clamping twice and require equivalent final configuration with no second degradation warning.
   - Payoff: Prevents repeat UI prompts for already settled configuration.
   - Check: Synthetic unsupported sampler and bounded output..
7. **src/runmal/backends/events.py UsageUpdate** — Nonnegative usage validation: Define typed handling for negative provider token counters while preserving unknown values as null.
   - Payoff: Keeps accounting meaningful.
   - Check: Fixture valid zero, missing and negative counters..
8. **src/runmal/backends/events.py Done** — Terminal event consistency: Add stream fixture requiring one terminal Done or Error and no ordinary deltas afterward in service consumer contract.
   - Payoff: Simplifies retry/success classification.
   - Check: Toy successful and interrupted streams..
9. **src/runmal/backends/events.py ErrorEvent** — Provider detail reference validation: Require opaque optional reference rather than direct arbitrary provider diagnostic content in UI event.
   - Payoff: Keeps troubleshooting references portable and minimal.
   - Check: Two synthetic opaque IDs and absent detail..
10. **src/runmal/backends/events.py UsageUpdate** — Partial usage lifecycle fixture: Define whether successive updates replace or overlay known counters and preserve unknown status across a final partial receipt.
   - Payoff: Prevent double-counted usage in streaming consumers.
   - Check: Two toy updates and final usage receipt..

Coverage note: 10 qualifying public proposals; bounded sample, no code changes or tests executed.
