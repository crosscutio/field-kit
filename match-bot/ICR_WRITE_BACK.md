**Community Geocoder → ICR write-back: decisions and assumptions for review**

The Community Geocoder will write the coordinates it finds back to the ICR Locations it pulled. Please confirm or correct each point below.

**Decisions**
1. **Write path:** the tool writes directly to the ICR FHIR server. It fetches the current Location, sets its position and saves only if nobody has changed it since (If-Match). If the coordinates changed after the pull, it refuses. It doesn't use kiln.
2. **What can be pushed:** dropped pins, manual links and auto matches. Existing coordinates can be replaced.
3. **Audit:** each update adds a Provenance record (activity "relocate", match-bot as the agent, the source survey responses as evidence) and a match-bot source tag on the Location.
4. **Server and sign-in:** writes reuse the FHIR server and credentials already used to pull survey responses.
5. **Choosing what to push:** a per-row preview shows old → new, the source and the distance moved. Fills start ticked and overwrites start unticked. Nothing is written until the user confirms.
6. **Boundary check:** a point outside its admin2 polygon (admin1 if there's no admin2) is blocked.
7. **Spatial index:** each update adds or refreshes the quadkey level-18 cell.
8. **Undo:** each push is logged, and Revert puts the previous position back if nobody has edited the Location since. The revert gets its own Provenance.

**Assumptions**
- A1: Editing Locations directly, with a Provenance on each change, is acceptable. The ICR's draft change-over-time proposal favours change-request Tasks instead.
- A2: The SDI Location `id` is the same as the FHIR Location id on the server we write to.
- A3: The forms credentials are allowed to write, and writes to the shared server are agreed with the ICR team first.
- A4: The FHIR server is the source of truth. The SDI shows pushed coordinates only after the next refresh, which ICR runs by hand.
- A5: ICR refreshes keep Locations without coordinates (kiln `--keep-without-geometry`). Today's `refresh.sh` doesn't pass that flag.
- A6: The Provenance activity code is `relocate` from `location-change-type`. That code system is only proposed and isn't in the IG yet.
- A7: The source tag uses a Crosscut code system: `https://crosscut.io/CodeSystem/match-bot|community-geocoder`.
- A8: The Provenance agent is the tool, not a named person.
- A9: The evidence is the survey responses behind the linked place. A dropped pin has no evidence beyond the push itself.
- A10: `partOf` is never changed. A point that falls in a different admin unit is blocked, not reparented.
- A11: The boundary check uses the ICR's own admin-unit polygons from the SDI.
- A12: Locations with an H3 cell are blocked, because recomputing H3 would need a new dependency.
- A13: Each Location is saved in its own transaction with its Provenance, so one conflict doesn't stop the others.
- A14: Only the Location changes. The facility Organization, catchment polygons and population Groups are not updated.
- A15: The per-row preview counts as the review for auto matches.
- A16: The ICR doesn't define Provenance yet: the IG has no Provenance profile or rules. We built the write-back's Provenance to conform to the FHIR R4 standard (https://hl7.org/fhir/R4/provenance.html) and to follow the rule proposed in `project/research/Georegistry-change-over-time-proposal.md` (§4.3, line 76): every accepted change produces a Provenance whose `target` is a versioned reference, with `agent`, a `location-change-type` activity, `reason`, and the evidence as `entity`. The proposal is a draft and nothing in the IG enforces it, so the ICR should be updated to adopt and enforce this rule.
- A17: `hapi.healthcampaigns.org` drops version numbers from references when it saves them (HAPI's default). This is a fixed rule on the `reference` field (it removes the `/_history/<n>` ending), applied by default so ordinary links stay current and searchable. Our first live push (Provenance `592210`) sent:

    ```json
    "target": [{ "reference": "Location/kogi-dummy-sn-7375c395eb/_history/2" }]
    ```

    and the server stored:

    ```json
    "target": [{ "reference": "Location/kogi-dummy-sn-7375c395eb" }]
    ```

    The previous-version link (`.../_history/1`) was stripped the same way. The receipt can still be matched to its version by timestamp, because the Location and its Provenance are written in one transaction. Enforcing the versioned-reference rule needs a server setting (see Questions).

**Questions**
- Which FHIR server is the production target: the hosted gateway or the planned Google Healthcare API store?
- Is direct editing acceptable for now, or is Task-based approval required from the start?
- Will ICR define the change-type code system and the tag system, or should we use the values in A6 and A7?
- What actually triggers the FHIR server to push changes to the SDI, who runs it, and can it be scheduled or triggered after a write-back? Right now match-bot pushes changes to the FHIR server, but they are not reflected in the SDI. The ICR repo has no scheduler or trigger; the SDI appears to change only when someone runs `tools/warehouse/refresh.sh --push` by hand.
- The SDI refresh now drops every location without coordinates, which is what match-bot exists to geocode. The 29 Oct refresh removed Nigeria's 194 uncoordinated Kogi dummy facilities from the SDI, although all 194 are still on the FHIR server. Cause: the refresh now runs `fhir-pipes refresh` (`ohs-foundation/fhir-pipes-rs`, the program `tools/warehouse/refresh.sh` calls), which hard-codes `keep_without_geometry: false` in `src/warehouse/fhir.rs` (twice) and `src/warehouse/files.rs`, with no setting to change it. Proposed fix, in order:
    1. A PR to `ohs-foundation/fhir-pipes-rs` adding a `keep_without_geometry` key to `fhir-pipes.toml` (default `false`, so other users are unaffected). Ready on a local branch (`refresh-keep-without-geometry`), tests passing, not yet sent.
    2. A new fhir-pipes build installed wherever the refresh runs.
    3. A one-line PR to `recodelabs/icr`: `keep_without_geometry = true` in `tools/warehouse/fhir-pipes.toml`. This must wait for step 2, because fhir-pipes rejects config keys it doesn't know.

    Is Matt happy to take these, and should the fhir-pipes PR come from a fork?
- Will the ICR adopt and enforce the proposed Provenance rule (A16)? If so, can the HAPI server keep versioned references for Provenance by adding `Provenance.target` and `Provenance.entity.what` to `dont_strip_versions_from_references_at_paths` in `tools/hapi/hapi.application.yaml` (A17)?
- Should auto matches need a minimum score before they can be pushed?
- Should an overwrite only be offered when the point moves more than a set distance?
