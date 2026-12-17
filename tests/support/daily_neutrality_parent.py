"""Literal observations of the fixed parent assembly: the E1 acceptance base with unit F.

Provenance: ``tests/support/daily_neutrality.py`` (its ``observe_case`` and ``flatten``)
was run on SQLite and on PostgreSQL 17.10 (a fresh migrated database per case), time
frozen at 2026-12-01 UTC, fixed identities and fixed synthetic key material, on the
F-parent tree: the E1 acceptance commit with unit F's own commits and none of E1's later
ones, namely F's side branch merged (28 commits) and the F branch's 13 later commits
cherry-picked (without the trial join).

These replace the literals first recorded from the E1 acceptance commit alone. Those still
reproduce exactly on it; before replacing them every difference was explained field by field
on the digests' pre-images, and only these moved: F's method identifiers
(source-daily/12 -> /14, /13 -> /15) in cache keys and stored results, in the replies
carrying a method version and in the ledger's derived_days sum (recomputed from the
relabelled rows: equal); F's (METHOD, SELECTED_METHOD) slot in the interpretation cursor
state (each paged next_cursor); the fixed-identity blocks of the tables sorted after F's
new model google_summary_discordant_days (resting_heart_rate rows: 0x69 -> 0x6a).

Facts per case and version: cold then warm build counts of the legacy and selected
methods; each stored cache row (revision, built revision, build count, stored text length
and SHA-256; its compact canonical UTF-8 SHA-256 separately); the ledger's
``derived_days`` digest; the package day proofs; the package's ``checks/daily*`` bytes
with (True) and without (False) derived rows; the SHA-256 of every ordinary response,
paged response and dashboard body (a compact daily reply in its summary detail without its
streams' observation_count, which S1.15 changes from the observation-list length to the
sealed member count, and its full digest as ``daily-full``); the storage after the reads.

Never regenerate these from the current tree to explain a difference.
"""

SQLITE = {
    "ordinary/only/builds": "1 1 0 0",
    "ordinary/only/derived_days": (
        "2 03d98896dd068126215ccce2550367ed962ccc4d078309e454e70833c66a0030"
    ),
    "ordinary/only/proofs": "1 5398c96677de21d82b368a88391ddc9ae00aaf729510fa4469840e0aa5c41efa",
    "ordinary/only/storage_after_reads": (
        "7351e87bffd5ab46e7bff07aa26ef356542712c28d0ca3bb8ae82a02d451e466"
    ),
    "ordinary/only/repeated": "True True",
    "ordinary/only/cache/2026-09-29 UTC source-daily/14": (
        "1 1 1 1601 2f754391bb6c96186257c9aa633dc07624d188b641dbf12e8818b504768d61a1"
    ),
    "ordinary/only/cache/2026-09-29 UTC source-daily/14 canonical": (
        "67ce008b1106e01fcbc79ffb9668a03cce92a1b2fbbc561c7fa80fb05b87aab4"
    ),
    "ordinary/only/cache/2026-09-29 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 4646 8cbe1257fa07b6cb1447a083391454139c53eac0dbea957f046fb5d049a6aaa2"
    ),
    "ordinary/only/cache/2026-09-29 UTC source-daily/15:140a3cc134027b34 canonical": (
        "e65df96f8d2f701f0195637dcce05d73046225f17c5fc801c385910d54d3ecd9"
    ),
    "ordinary/only/package/True/checks/daily.jsonl": (
        "1082a435989b00ac2ff7fecc370cff27052678c766f7f256dd5fb56f962a5ebd"
    ),
    "ordinary/only/package/False/checks/daily.jsonl": (
        "1082a435989b00ac2ff7fecc370cff27052678c766f7f256dd5fb56f962a5ebd"
    ),
    "ordinary/only/baseline": "e1933d27b795df5a837377cc66b6adcce725b2c24c00076a2d1d55b1d12d7969",
    "ordinary/only/baseline-streams": (
        "68905fe58a7f6d64ff83b5d6bcd2f6f6072eb673131815584c1791cb006d8b3f"
    ),
    "ordinary/only/baseline-selected": (
        "55593d64e560a17d9dd5be3a8dc7336b259705c95e62f5e47d2ec21ea03a2cfe"
    ),
    "ordinary/only/baseline-selected-steps": (
        "d8c967ab7090449efa9caede7270ae4e119f2471256ce1abb272c88b146c3a42"
    ),
    "ordinary/only/analyze": "6b5783ba57086b40fac596d48d73d20a77365886b6f0378ec29845d83088c80e",
    "ordinary/only/relationship": (
        "dd89b2433c603129ee5b858a502c30e3a78ab91ee54eb85d56efde99c0a5e938"
    ),
    "ordinary/only/sleep": "3f518a17974daf345c970b2e1b3970d49b072f4a76f4102f4ccedd7563938bad",
    "ordinary/only/sleep-selected": (
        "7e32d337d2cd863f263d76ea9cfd601e09bfb9cf7cb94d9538da6d2d517497cd"
    ),
    "ordinary/only/daily": "c74a3cc5d8521963c218acaac3324a0f9b78176707d328e77fb662f7b004b1a9",
    "ordinary/only/baseline-streams-paged/0": (
        "a05c06f34b2a8d7ae2244d8d4f775a0254332c02e4da9e2bf339dbeaaff3a15b"
    ),
    "ordinary/only/baseline-streams-paged/1": (
        "2948cb590deed774c91be04568c0f06dacf1e727db3e945bf071c49de0639c5c"
    ),
    "ordinary/only/dashboard/board": (
        "200 7defa3759a9bb29d6981b963771b235d26b62ec2840f212ac9ee9fdcdee287e1"
    ),
    "ordinary/only/dashboard/baseline": (
        "200 ad76d056ac78c3f47a66053843be77bd5329076138e10f24b34645ebbbb8656d"
    ),
    "ordinary/only/dashboard/baseline-displayed": (
        "200 ad76d056ac78c3f47a66053843be77bd5329076138e10f24b34645ebbbb8656d"
    ),
    "ordinary/only/dashboard/baseline-displayed/rows": '{"resting_bpm":0,"steps":1}',
    "mixed/only/builds": "1 1 0 0",
    "mixed/only/derived_days": "2 a32ff6771a9b4042a5e6e17fd25de74c1e08cd7ee74ddcf3b918d527c8a812bd",
    "mixed/only/proofs": "1 ab31bea277edc6d22d86cb3301d6ef0efa65e0c6525439cfcdf6e6a4fbdec745",
    "mixed/only/storage_after_reads": (
        "9e2ed926e53b1b142015d343e5b743240e8053aa12f85f1b56699f1628128f19"
    ),
    "mixed/only/repeated": "True True",
    "mixed/only/cache/2026-09-29 UTC source-daily/14": (
        "1 1 1 3392 bba33f480903f5d1441d09e74e170381d709bda347dc9fb05af5ce72d6b93ec0"
    ),
    "mixed/only/cache/2026-09-29 UTC source-daily/14 canonical": (
        "9613411a8ae82fc65b50ff1828b8ab6883733cf35c3fb485880d8dadc08798cc"
    ),
    "mixed/only/cache/2026-09-29 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 7675 4a26e44b78074037489408a57addf2e0da157c36385982c58a81d3aeee204eb6"
    ),
    "mixed/only/cache/2026-09-29 UTC source-daily/15:140a3cc134027b34 canonical": (
        "8ce4644e5cada09db3ccffb7ece68fdd7de2776a7f46ef2dcbff2d5515a2bccb"
    ),
    "mixed/only/package/True/checks/daily.jsonl": (
        "37655fbdca220ea7dfce87951781dfe5bd8e6c2c3800c072bc6c4761c42c2090"
    ),
    "mixed/only/package/False/checks/daily.jsonl": (
        "37655fbdca220ea7dfce87951781dfe5bd8e6c2c3800c072bc6c4761c42c2090"
    ),
    "mixed/only/baseline": "4f47f891e805899daa2528bb05126091e34e029995cdcd9dad9a2cd31ec9d584",
    "mixed/only/baseline-streams": (
        "c86f51a02e5f7c47df4e06a496e77e9b6c09d9df580ff75a6187128b971bef78"
    ),
    "mixed/only/baseline-selected": (
        "e904def731cfe92c87697adc70f159a4e10c4fbfe541a8efa804890f799fdcf7"
    ),
    "mixed/only/baseline-selected-steps": (
        "235d0640a6ea85558c03ec41bf826972bfeb124cbd69665be66e56bb2503ef58"
    ),
    "mixed/only/analyze": "41c21db21fa52eff47b9164cb7aa74a31076b4c69815f1fc76776adbb2b242e5",
    "mixed/only/relationship": "83e02fcc2647f2ed9d2b576f7661271ec0e806d2c18da4fa6338dad818bbd6c6",
    "mixed/only/sleep": "45d0a0a2239c0e46d0d136a94cba82498c1be51242298928f581b9dc5663e60b",
    "mixed/only/sleep-selected": "7347967b8c0603a44495bd5821896197c32c39288b4d8fcb3fb4cc72950327c0",
    "mixed/only/daily": "8183fb37709b6bc748e1b37b0527564edc48c081de79a5588111299cc5e56739",
    "mixed/only/baseline-streams-paged/0": (
        "22631218631a460ae41080e49e7872f9ec634a2672117f7dc9d2642555f98456"
    ),
    "mixed/only/baseline-streams-paged/1": (
        "92050a7b26b7f68aa79d5f34d1f631fddb86df1c555afc50cf529e6ee3054a2c"
    ),
    "mixed/only/baseline-streams-paged/2": (
        "15eedba2b9f695e843357638540bade6bc4c1a30397d4f47be97fb01286c1723"
    ),
    "mixed/only/dashboard/board": (
        "200 4e4b16fee1e79e52cf220989948503657a1073f4348f8715074f42841fa6b442"
    ),
    "mixed/only/dashboard/baseline": (
        "200 cf5b27bda4a5f7caf44233dcad7999512f2c7d74d6d75f10e2bd5e2a22952e92"
    ),
    "mixed/only/dashboard/baseline-displayed": (
        "200 cf5b27bda4a5f7caf44233dcad7999512f2c7d74d6d75f10e2bd5e2a22952e92"
    ),
    "mixed/only/dashboard/baseline-displayed/rows": '{"resting_bpm":0,"sleep_seconds":1,"steps":2}',
    "neighbor/only/builds": "1 1 0 0",
    "neighbor/only/derived_days": (
        "2 cbcc183f7250adfea8ae403e328b05e8278c0862a95ab92759c77498b564fdbc"
    ),
    "neighbor/only/proofs": "1 a8ab55251710139b674cf1ff1c1f2e21ba9373091485c5212f509c1475244dbe",
    "neighbor/only/storage_after_reads": (
        "d2e367ac6caa7f505471d0054858f298e577339e018ab896299ae4302bb6ec8a"
    ),
    "neighbor/only/repeated": "True True",
    "neighbor/only/cache/2026-09-29 UTC source-daily/14": (
        "1 1 1 2631 2a38204bf6ce21aae15f4ef62f3b20675fd1c668cdc212243da6100f44376f3e"
    ),
    "neighbor/only/cache/2026-09-29 UTC source-daily/14 canonical": (
        "da3c020c0837dd495df4530496d8544573469df70250ff7b428a802b4b6ce59d"
    ),
    "neighbor/only/cache/2026-09-29 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 6117 54b18f0d7c56f8af2db012d9a5abf7d26773d13fedde104669211aabdcbe0586"
    ),
    "neighbor/only/cache/2026-09-29 UTC source-daily/15:140a3cc134027b34 canonical": (
        "5185c3eb83f33d43c92f22a8d686875215cc93aa6da101fe47f3a9b88a36efe0"
    ),
    "neighbor/only/package/True/checks/daily.jsonl": (
        "6e542b2a370496540126992b2f7501eb65037c7db3a07bcff243e75340617446"
    ),
    "neighbor/only/package/False/checks/daily.jsonl": (
        "6e542b2a370496540126992b2f7501eb65037c7db3a07bcff243e75340617446"
    ),
    "neighbor/only/baseline": "ef3f35db597ec367f81a1757c1d0035494ba433b2fba1c1857e5b2623efdd1d8",
    "neighbor/only/baseline-streams": (
        "0dc9fc4109c1eeaf8f17d21bfd0ffeb62af1536d05f6d79cdcf86121bf0dc2aa"
    ),
    "neighbor/only/baseline-selected": (
        "39094eba5dc8457b08f22b09025930b25b1f1aa6a78ca97cd79168db502d423d"
    ),
    "neighbor/only/baseline-selected-steps": (
        "ce05c6a0ca7b97576298244d1388cc49373a70df8ebfa735f061baa601337a4a"
    ),
    "neighbor/only/analyze": "67d804cab5967a5f49414da58d49e015374feb71bfd5a9173c3ee57fcb357b9c",
    "neighbor/only/relationship": (
        "61c9b965f003aee73a350b1f090c696fed222c7a84ceb52a853baf2e7d12432d"
    ),
    "neighbor/only/sleep": "3f518a17974daf345c970b2e1b3970d49b072f4a76f4102f4ccedd7563938bad",
    "neighbor/only/sleep-selected": (
        "7e32d337d2cd863f263d76ea9cfd601e09bfb9cf7cb94d9538da6d2d517497cd"
    ),
    "neighbor/only/daily": "c9d695dd027d399c7ec294d0fc8588d1954e2b7b5fbda6b6d88db9c86af92b59",
    "neighbor/only/baseline-streams-paged/0": (
        "b8146c600c30b7d1433dfdfd3d4656ba9f20fbdbc3fc8004bfa1a0563b3907f5"
    ),
    "neighbor/only/baseline-streams-paged/1": (
        "d13c28298a594281c6e74d8f964343ec62cc52ffa1c33499a4a75867895c823b"
    ),
    "neighbor/only/baseline-streams-paged/2": (
        "463871acbfff57c5ac73c072d7280b8b04e9dba5209e8620e96ada9782e29448"
    ),
    "neighbor/only/dashboard/board": (
        "200 e64984ec8b0946cf6326b542212231d18bd5af9134efd94efc1e030d6f698934"
    ),
    "neighbor/only/dashboard/baseline": (
        "200 e17b7d1133995ed79c055ee4efaa7da46421481196ef733db66a9ace4eb23382"
    ),
    "neighbor/only/dashboard/baseline-displayed": (
        "200 e17b7d1133995ed79c055ee4efaa7da46421481196ef733db66a9ace4eb23382"
    ),
    "neighbor/only/dashboard/baseline-displayed/rows": '{"spo2":1,"steps":2}',
    "mixed-sleep/only/builds": "1 1 0 0",
    "mixed-sleep/only/derived_days": (
        "2 b975a504c54bd906e899940145bf8289d8aedf6869c74f299302886c6e2a4b03"
    ),
    "mixed-sleep/only/proofs": "1 08ef84925295cb6c0bb65a60be4605f72afc21f9b5a4c485feaf26ee9e6f0877",
    "mixed-sleep/only/storage_after_reads": (
        "0976b9eaaadae8c5214dc94b2e1bdcb3864a531d151fe5a79d34c6dd3ca65d5f"
    ),
    "mixed-sleep/only/repeated": "True True",
    "mixed-sleep/only/cache/2026-09-29 UTC source-daily/14": (
        "1 1 1 3223 cbad570a01419cdb4cd46f52bdb083c9c48d52caec7ddeef2b5c932d7f3bc653"
    ),
    "mixed-sleep/only/cache/2026-09-29 UTC source-daily/14 canonical": (
        "e9a35f40bda1dbb911e745931671fd142c22f49ded1e32f071cabe15ff67c4a2"
    ),
    "mixed-sleep/only/cache/2026-09-29 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 7493 65057a0e7e0cc44050b9918f2fac6762ab8b406cab691f64cd963b167195b2af"
    ),
    "mixed-sleep/only/cache/2026-09-29 UTC source-daily/15:140a3cc134027b34 canonical": (
        "a2264e3d9a5bfb807e62108a633400bdf388f5bb434ded6696917ed1fde73b12"
    ),
    "mixed-sleep/only/package/True/checks/daily.jsonl": (
        "d1b1468e416fda2581a02d81e9e755c6041579d6478ca4585dcbf23d25b0acb0"
    ),
    "mixed-sleep/only/package/False/checks/daily.jsonl": (
        "d1b1468e416fda2581a02d81e9e755c6041579d6478ca4585dcbf23d25b0acb0"
    ),
    "mixed-sleep/only/baseline": "a10ab0458baedd0013e8f04d7d1e67f8255a3bbbdb1d65a483f345d3945722d9",
    "mixed-sleep/only/baseline-streams": (
        "ad2114afa943a303ffb9f9975e1414408132c757db47da2cf586fd6696554b19"
    ),
    "mixed-sleep/only/baseline-selected": (
        "099302dfdcbbb5ea2ee04b40630b80aaf033d82f0af226ad83bc2062d92d647e"
    ),
    "mixed-sleep/only/baseline-selected-steps": (
        "40b8d50a0e18464df36ee876328081e629671b3e5b7efd2a162ce80f8fd3f4eb"
    ),
    "mixed-sleep/only/analyze": "49bbadcd31360dd3f4b5cc092decf7d1291b257a156c308ea907fb631b572f44",
    "mixed-sleep/only/relationship": (
        "423b3f477c846e90e3b22ce08f9bfb13498335ddb9faaec23d1826b098add1d2"
    ),
    "mixed-sleep/only/sleep": "da5b2546f21f5e7e738b5bd653d3c2a92b973c37683722d2469153a84dac1509",
    "mixed-sleep/only/sleep-selected": (
        "1ac5c2d44f3ab5ebb95a6132977ce7b1194d34bc7be21c3ecc86c449f3dcd414"
    ),
    "mixed-sleep/only/daily": "ce6347958c04c618ca2ccd1b3557b2a7cf5a7f2abf453d9af9fdc2048e777292",
    "mixed-sleep/only/baseline-streams-paged/0": (
        "ad2114afa943a303ffb9f9975e1414408132c757db47da2cf586fd6696554b19"
    ),
    "mixed-sleep/only/dashboard/board": (
        "200 42dc74e48471981a1bb57caaa4c0bfdf7a70ae1495be6a904e42976f916f5d47"
    ),
    "mixed-sleep/only/dashboard/baseline": (
        "200 154465f15567c2310a5d2e81d8c35058687742016ba4c760e8842912b49cee5b"
    ),
    "mixed-sleep/only/dashboard/baseline-displayed": (
        "200 154465f15567c2310a5d2e81d8c35058687742016ba4c760e8842912b49cee5b"
    ),
    "mixed-sleep/only/dashboard/baseline-displayed/rows": '{"sleep_seconds":0}',
    "multi-day-steps/only/builds": "3 3 0 0",
    "multi-day-steps/only/derived_days": (
        "6 6cf4c49062cb05e7e7d28056e13fa90663480e63baa7dedbfd21c80982c88901"
    ),
    "multi-day-steps/only/proofs": (
        "3 7b492ff52e63fab0cbb7113e1eb654c386b5654e5f5722bca46b705bf3dbfc4c"
    ),
    "multi-day-steps/only/storage_after_reads": (
        "2e30a4e38b026e90a95620e93f05e30a927b1a9ffe5744f085d138cdff089dcb"
    ),
    "multi-day-steps/only/repeated": "True True",
    "multi-day-steps/only/cache/2026-09-28 UTC source-daily/14": (
        "1 1 1 983 226abe0fa3f94507c9cb9e1c6a1940e23aba49dc72c8f7439922b68dc6101ece"
    ),
    "multi-day-steps/only/cache/2026-09-28 UTC source-daily/14 canonical": (
        "ecc3ff0088b05d52c9d5f8ee58bb5930114a647396574316d4f97b3b2a492e63"
    ),
    "multi-day-steps/only/cache/2026-09-28 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 3619 0757dbe81f2acf761afceb5a3edd3dcf113c96254a9ae530ccb291f3c6cacec0"
    ),
    "multi-day-steps/only/cache/2026-09-28 UTC source-daily/15:140a3cc134027b34 canonical": (
        "b12254ad732c6fc1f755f438389e91d98be14cb8ce7c0c71bd036abbd51a1d51"
    ),
    "multi-day-steps/only/cache/2026-09-29 UTC source-daily/14": (
        "1 1 1 1511 6a8101f0f87c3424620457e072683edb7765979c6dd94c0cee1f131f3673d304"
    ),
    "multi-day-steps/only/cache/2026-09-29 UTC source-daily/14 canonical": (
        "5420967049c8e8c9a39bc6be6dfd55589f540f5c35944b5d91e945b3c4ac8997"
    ),
    "multi-day-steps/only/cache/2026-09-29 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 4810 c9c9ebc93a01d265d70c0bd73d0045deb5dc3bbf8a7adf0ab27e349e26270fa3"
    ),
    "multi-day-steps/only/cache/2026-09-29 UTC source-daily/15:140a3cc134027b34 canonical": (
        "734df701d86e8013b1fc3498e79406f8fd7bee2da25bbbfd952225153ed0fc5e"
    ),
    "multi-day-steps/only/cache/2026-09-30 UTC source-daily/14": (
        "1 1 1 982 97113aaaf2fca483e90c5fcd2c0af58723a80683c95dff193b18ddab834b3af1"
    ),
    "multi-day-steps/only/cache/2026-09-30 UTC source-daily/14 canonical": (
        "285027ea58a05bb7d7a6e322653cac743b26c20176f0709bd2ac4e9284bd2e49"
    ),
    "multi-day-steps/only/cache/2026-09-30 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 3618 e78e4efd3acc8718bf5b2e9d183ff3e6a6937c46e4ad0aa7dd9d458590f36c16"
    ),
    "multi-day-steps/only/cache/2026-09-30 UTC source-daily/15:140a3cc134027b34 canonical": (
        "cfb21dfe89161f8f64d4a549bf63536b14692454afa2f8df7c967509675e32cf"
    ),
    "multi-day-steps/only/package/True/checks/daily.jsonl": (
        "7507b77992ef702b03b6d331485a2665c68f44947b5ffab12ba7ea61f84c67ea"
    ),
    "multi-day-steps/only/package/False/checks/daily.jsonl": (
        "7507b77992ef702b03b6d331485a2665c68f44947b5ffab12ba7ea61f84c67ea"
    ),
    "multi-day-steps/only/baseline": (
        "d24c76ec34e8bf7b80f6cc028f3a827b6f5b6d0d7b7047269b1844b42bcee11e"
    ),
    "multi-day-steps/only/baseline-streams": (
        "01736b1eb46bd1080f4c4d9efb555d9726de08e87346e857d3b4e3d7fccf19d8"
    ),
    "multi-day-steps/only/baseline-selected": (
        "3efd40cdbd8fb15ba40bf4d48740b73f3ac05552031405ca37f3faf9b40de99d"
    ),
    "multi-day-steps/only/baseline-selected-steps": (
        "3efd40cdbd8fb15ba40bf4d48740b73f3ac05552031405ca37f3faf9b40de99d"
    ),
    "multi-day-steps/only/analyze": (
        "dabcd0941cf8034013ebacee3c0bb5ca7edafe76300c744449eb9e722d4b1b0a"
    ),
    "multi-day-steps/only/relationship": (
        "9c2a9f31cd7e12ed826a3621025c08203c62f8ba5d2e8fb8a627917536e21da3"
    ),
    "multi-day-steps/only/sleep": (
        "56370fd3793a94de789d9561c3ff1873b2f72697cd79e74f7d269947d86e04d7"
    ),
    "multi-day-steps/only/sleep-selected": (
        "ea3b7b974cbfe24146ecd05706fbe8ab39702e6f5ccd4d8f5e0852643ba46fd1"
    ),
    "multi-day-steps/only/daily": (
        "f71a456ae19b91df220beb63fc52bd493edf11286b7558e5a55da7b653e8134e"
    ),
    "multi-day-steps/only/baseline-streams-paged/0": (
        "76fd6dea49173aabdbdcd555f53460fa46927e7d4c54e756d87423bc82a8423a"
    ),
    "multi-day-steps/only/baseline-streams-paged/1": (
        "c47e0d8bd208fdc17675ee78c41ff4705579e71bf24c4a68233bd027d06a94a0"
    ),
    "multi-day-steps/only/baseline-streams-paged/2": (
        "a0987b7f7d52fdf72e9aa037c9aafb62e442e7a97d2700c2f0620d4998ec151d"
    ),
    "multi-day-steps/only/dashboard/board": (
        "200 a79454ca33e39b838795d9a2dbe050a786021b2669079a06d7659fbde7b80118"
    ),
    "multi-day-steps/only/dashboard/baseline": (
        "200 9eba804828825e45ef2a82f5d391c3a82ee6e3c1077b8a3b71dae15a75a77263"
    ),
    "multi-day-steps/only/dashboard/baseline-displayed": (
        "200 9eba804828825e45ef2a82f5d391c3a82ee6e3c1077b8a3b71dae15a75a77263"
    ),
    "multi-day-steps/only/dashboard/baseline-displayed/rows": '{"steps":0}',
    "sixty-five/only/builds": "1 1 0 0",
    "sixty-five/only/derived_days": (
        "2 be6ac3e8683f1b25f6aa51ab523453ddc0a5d0fff67cfc70dfc52cb98c8ba67e"
    ),
    "sixty-five/only/proofs": "1 c7df7843faa954235eb68cc4658d262f9f6eb2feedac18504f9f5112d0c1d9bd",
    "sixty-five/only/storage_after_reads": (
        "e748179570eb54f3a52037755867ab8b850f92259ed1c9bd0945a1dd111562ab"
    ),
    "sixty-five/only/repeated": "True True",
    "sixty-five/only/cache/2026-09-29 UTC source-daily/14": (
        "1 1 1 18083 873969c639888d921ae2e08617a93baeceee44c555f63ef3c3111fb0936e39a1"
    ),
    "sixty-five/only/cache/2026-09-29 UTC source-daily/14 canonical": (
        "429f5a8db77e683b7dfc36a1946f73db6bde0c8ca7192f63c0fe7b2846b55ba0"
    ),
    "sixty-five/only/cache/2026-09-29 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 42006 2f50eb765d97fc40c37997a83bc1506a8501215b46b442892f8203d598ed0249"
    ),
    "sixty-five/only/cache/2026-09-29 UTC source-daily/15:140a3cc134027b34 canonical": (
        "42594a1ff5fa8ab1c2f5e3981ca9b8b65caef7443c6a654e5da17dc9ee4bb7cc"
    ),
    "sixty-five/only/package/True/checks/daily.jsonl": (
        "b5ee070f0b3aca726175e9451498480e0d4197d9ccc8a391d7d39f3db6683d2a"
    ),
    "sixty-five/only/package/False/checks/daily.jsonl": (
        "b5ee070f0b3aca726175e9451498480e0d4197d9ccc8a391d7d39f3db6683d2a"
    ),
    "sixty-five/only/baseline": "f88583e1571409533a7349095e7ad2aa632fccb649ab76417ab02b14b1a50e37",
    "sixty-five/only/baseline-streams": (
        "9bbcdd402a517ad9f73450f5ecb23d6bb3c3123d36df9c1e8d89ed454b29fe83"
    ),
    "sixty-five/only/baseline-selected": (
        "707e46a4eae2cfa3a0533437ee50b0b5a74c14f2c96030edf11692411c2af3db"
    ),
    "sixty-five/only/baseline-selected-steps": (
        "707e46a4eae2cfa3a0533437ee50b0b5a74c14f2c96030edf11692411c2af3db"
    ),
    "sixty-five/only/analyze": "5520cf68b9d9954f83d34f1057f969e1ef1f0899e074fe0383c7c820e61246e8",
    "sixty-five/only/relationship": (
        "d02e888e35ce9b02bad9fff303d04708fac795872b6b078d6bdf59f3f72a1c08"
    ),
    "sixty-five/only/sleep": "3f518a17974daf345c970b2e1b3970d49b072f4a76f4102f4ccedd7563938bad",
    "sixty-five/only/sleep-selected": (
        "7e32d337d2cd863f263d76ea9cfd601e09bfb9cf7cb94d9538da6d2d517497cd"
    ),
    "sixty-five/only/daily": "aa53ce04288189f11557a98423114356d93ea9b1944b82f25542921a1424f190",
    "sixty-five/only/baseline-streams-paged/0": (
        "9bbcdd402a517ad9f73450f5ecb23d6bb3c3123d36df9c1e8d89ed454b29fe83"
    ),
    "sixty-five/only/dashboard/board": (
        "200 4a9122971d17ab22b329a49d1ad3e20fa33f395fd5083d41aeac4c7466ac6bf9"
    ),
    "sixty-five/only/dashboard/baseline": (
        "200 b9631572d51135181080200f063acf8197a0d7b21df459890ec07c10806699ab"
    ),
    "sixty-five/only/dashboard/baseline-displayed": (
        "200 81849337657b618b7ef293d7a151147910ad53f7b3b5bf10566f65798e9949ac"
    ),
    "sixty-five/only/dashboard/baseline-displayed/rows": "{}",
    "three-providers/only/builds": "5 5 0 0",
    "three-providers/only/derived_days": (
        "10 984d65b09e5b26f0478d22bd166cd6db86a382447592f903eb833d593b2fd0f9"
    ),
    "three-providers/only/proofs": (
        "3 4132d4453048c86374aad621ae41cf647516e6341bf9119bf4996b80741b8317"
    ),
    "three-providers/only/storage_after_reads": (
        "df6fe868c858f4c1763d61635863bdce360438a1cd60f0729557b4c3e9921a41"
    ),
    "three-providers/only/repeated": "True True",
    "three-providers/only/cache/2026-09-28 UTC source-daily/14": (
        "1 1 1 1054 59c3f864a899f5c7f3a426fa540b645fa48f1071837591657aab7bebba7990a6"
    ),
    "three-providers/only/cache/2026-09-28 UTC source-daily/14 canonical": (
        "228b926dfbe6632fad41936ea96a18966db3b8600909a31634a615a35bb903bd"
    ),
    "three-providers/only/cache/2026-09-28 UTC source-daily/15:8e61a925561fa685": (
        "1 1 1 3517 906e1b8292913edfc0ba5f2673db545b23b1db2a02918b570fd6c46e4781e71a"
    ),
    "three-providers/only/cache/2026-09-28 UTC source-daily/15:8e61a925561fa685 canonical": (
        "ffdc3586c2f970578b1ea259638ea4ac8f9ae8d73f0331bb025ba4f07adbd0f4"
    ),
    "three-providers/only/cache/2026-09-29 UTC source-daily/14": (
        "1 1 1 918 67ee4527131e5758dc36fb2a87f549611deabddee2dabd4f6bde2d7447a0c70f"
    ),
    "three-providers/only/cache/2026-09-29 UTC source-daily/14 canonical": (
        "16776c97f379b4b3bc3ee2672f6bef494eaf73d94b6ddeeee3beff20c0ee52ca"
    ),
    "three-providers/only/cache/2026-09-29 UTC source-daily/15:8e61a925561fa685": (
        "1 1 1 5901 c1e954c6714d7c1047a4e552d38901a600784e647693c914aaf1f9d583f94975"
    ),
    "three-providers/only/cache/2026-09-29 UTC source-daily/15:8e61a925561fa685 canonical": (
        "4ef24cf92a171b80f64898019ed4c8b48de9b8f1a9b1572eb7c53b9aabeb266a"
    ),
    "three-providers/only/cache/2026-09-30 UTC source-daily/14": (
        "1 1 1 1054 9173b8cec8d443f2b2989862a4928599893ea0b5aa307843f5726e3966aa7f91"
    ),
    "three-providers/only/cache/2026-09-30 UTC source-daily/14 canonical": (
        "e513df4671ef2f7536954b0adca7bda1fef5b72ec196ceaab1d6ab6844411500"
    ),
    "three-providers/only/cache/2026-09-30 UTC source-daily/15:8e61a925561fa685": (
        "1 1 1 5888 c3b766cb0a63a39bd359a930b91601833ab4cb330ffc1e2d6e748929c54b66cb"
    ),
    "three-providers/only/cache/2026-09-30 UTC source-daily/15:8e61a925561fa685 canonical": (
        "2aa239fd0317ca33d380aa3fed6edb1a73138db0e47270ec0cc4bff312559664"
    ),
    "three-providers/only/cache/2026-10-01 UTC source-daily/14": (
        "1 1 1 1054 7d89788f3a97024beb30d85b85fc8241f9754aa09702535998e9a203a7d6c2bc"
    ),
    "three-providers/only/cache/2026-10-01 UTC source-daily/14 canonical": (
        "f75827de698d7ce0d4829ba2a74209666a1d87068f19b8b317b07992b033bdcb"
    ),
    "three-providers/only/cache/2026-10-01 UTC source-daily/15:8e61a925561fa685": (
        "1 1 1 4682 31792b13ecd2bb0448f196bf62c2845756f8e26a7b97dbe8bb4299d3f679ecf8"
    ),
    "three-providers/only/cache/2026-10-01 UTC source-daily/15:8e61a925561fa685 canonical": (
        "f943a5adcbfc0a67de1bfd8bd2a4e120ea170957694ec4ba0c91566d11952deb"
    ),
    "three-providers/only/cache/2026-10-02 UTC source-daily/14": (
        "1 1 1 1054 7bf1d5cbf64e7774f28e7b68780b048a8c23c270966898aebaa948ee41b73ceb"
    ),
    "three-providers/only/cache/2026-10-02 UTC source-daily/14 canonical": (
        "518febd275a3376ebd98811189287e0a9ebd2c305ebcb40c780430bc4d98b751"
    ),
    "three-providers/only/cache/2026-10-02 UTC source-daily/15:8e61a925561fa685": (
        "1 1 1 3517 3ba392902d3ce437caba4594ea0fed8ad102fb706da1df6aff834321b18b60c2"
    ),
    "three-providers/only/cache/2026-10-02 UTC source-daily/15:8e61a925561fa685 canonical": (
        "15e8a9b61e9f0f49044227ab459a5e39b2bc133cf8fa81521b49b0c7b8a68d78"
    ),
    "three-providers/only/package/True/checks/daily.jsonl": (
        "9d46aa70e2c1de7960280b3c7fe071d79c4c9c3a85d3ca0c2fee81c6dab0644e"
    ),
    "three-providers/only/package/False/checks/daily.jsonl": (
        "9d46aa70e2c1de7960280b3c7fe071d79c4c9c3a85d3ca0c2fee81c6dab0644e"
    ),
    "three-providers/only/baseline": (
        "bc524014dfb7169c44eccd7bcad069a136521e6c9dfc5576e1a45efde5099169"
    ),
    "three-providers/only/baseline-streams": (
        "7557a679053f475f4ae1a1930c91c000c2466129c230c3026b38a36aeae9a7bd"
    ),
    "three-providers/only/baseline-selected": (
        "1368757b70587be560e8a04bc8244c03bdab1316133132af572a1758e15c8469"
    ),
    "three-providers/only/baseline-selected-steps": (
        "0eb91b2ffe2553b0704b77921601640021699743517a050608d0413dd27da961"
    ),
    "three-providers/only/analyze": (
        "62ce55eaec43b5504555c93088d5d5d8efbcdc030228370c5cf812eb59bd8b29"
    ),
    "three-providers/only/relationship": (
        "41f266b771430eeaf6fbe8b680f19ad8952597d2aeddddfc2674c35ca15365bb"
    ),
    "three-providers/only/sleep": (
        "c44cae890de84924137ed6d33cdd3dc20062ea9cb8ed06839a5d0074c9b10826"
    ),
    "three-providers/only/sleep-selected": (
        "44f7dd6baf3ae437e87ab47acf386277c7705506978e63c68a5bd7b566d6fbb6"
    ),
    "three-providers/only/daily": (
        "cd708184b097423aa5a180ea09510a917191b887ab147d98b2849d50a2367277"
    ),
    "three-providers/only/baseline-streams-paged/0": (
        "76a051d9c9a417a6cf559a8c63c2c2041709bca2b5093695b00eed11c246cb85"
    ),
    "three-providers/only/baseline-streams-paged/1": (
        "d4c305c6f38cb17fb7906946bbaf1926cf4bb4eb96e3675d283854d61c85b13d"
    ),
    "three-providers/only/baseline-streams-paged/2": (
        "25ba4a72b86f29e60bfe01f628e5ce0372de9c0ebeddcc266d5b45e859bcc65a"
    ),
    "three-providers/only/baseline-streams-paged/3": (
        "d800269695bcb6b5c1bd88f45622f66113eac71f86733aec9da8e6a1f7929553"
    ),
    "three-providers/only/baseline-streams-paged/4": (
        "17a9637bb84ef4e44a7220973d1c217d816cf3e25f9047b28bd25c4c54b94b47"
    ),
    "three-providers/only/baseline-streams-paged/5": (
        "486a3d21860b99e93c0fd39c189f6adfe3e50b3119cd95dde22a571507acbfac"
    ),
    "three-providers/only/baseline-streams-paged/6": (
        "5130fa549c5e7b090bd13a22cb7afb6d98024ae8649aa6fab3827b7c2ba7c991"
    ),
    "three-providers/only/baseline-streams-paged/7": (
        "f0de6ab22868f2978124167738c5947a76a1b8f4fb2147931ab31638e266c9cf"
    ),
    "three-providers/only/baseline-streams-paged/8": (
        "7d7270b1ffe04e9a24e1d327edefd8b3750eaa77e27014b7ea6d7335af17b375"
    ),
    "three-providers/only/baseline-streams-paged/9": (
        "96c227e6d02485a7bea52052324f766aadaffe88c1e52304ba0405f557ad50b9"
    ),
    "three-providers/only/dashboard/board": (
        "200 8f6a7248c2c8a0b6fc01d8b67370511cc624719837ce844236caa6de61bbfd7e"
    ),
    "three-providers/only/dashboard/baseline": (
        "200 cc6aceb3e595ab384c706325dbf9fc829215083beba7dae8031439e15a2efa3b"
    ),
    "correction/awake-3601/builds": "1 1 0 0",
    "correction/awake-3601/derived_days": (
        "2 19f74fd840e82a729fbb42e36c16dbd8695700d13afe69757549262c2d5d6b71"
    ),
    "correction/awake-3601/proofs": (
        "1 7c3fb065c206c58e41e96abbd5f7b1e889d357eb1b7e423a0d4c1eaab9339537"
    ),
    "correction/awake-3601/storage_after_reads": (
        "932b77e866b83fdceecc16e2b4b81a73ed04c79f72b90ceb0a8e08c3f15aa818"
    ),
    "correction/awake-3601/repeated": "True True",
    "correction/awake-3601/cache/2026-09-29 UTC source-daily/14": (
        "1 1 1 34278 d46416624ee2534873d5cb74adf194b2a79e0516c4211103582d33c631d66776"
    ),
    "correction/awake-3601/cache/2026-09-29 UTC source-daily/14 canonical": (
        "fdbdd62113fc072e2c0198c46332e55dd407ced50d6d9c11ffde766e8d5ada95"
    ),
    "correction/awake-3601/cache/2026-09-29 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 100038 d8668072e01bd023d1c2cdc70a342b07b3ad2e91f6fc231ff61433b6cb5c2b79"
    ),
    "correction/awake-3601/cache/2026-09-29 UTC source-daily/15:140a3cc134027b34 canonical": (
        "f2538c50a2e2023f5030af4b16d9a1ea97acb8039024670b0c64bf90b50bd274"
    ),
    "correction/awake-3601/package/True/checks/daily.jsonl": (
        "b5ccdf6850b22ec98ab34d1bbff1779764e7bd16995d147800fdf2a1297a6a3e"
    ),
    "correction/awake-3601/package/False/checks/daily.jsonl": (
        "b5ccdf6850b22ec98ab34d1bbff1779764e7bd16995d147800fdf2a1297a6a3e"
    ),
    "correction/awake-3601/baseline": (
        "fafd32115830ad481b860ba9f52889808ea0459721fdd9298df590a86e7cb22b"
    ),
    "correction/awake-3601/baseline-streams": (
        "218410fd4623763710b7d9bdf4bd624f34811b27f96f4273515bd5fe30ba84d1"
    ),
    "correction/awake-3601/baseline-selected": (
        "bd547937836a07f8bf3cea69b50ab9a65ce9238264a4efeaa20b1f3ba9d26b9a"
    ),
    "correction/awake-3601/baseline-selected-steps": (
        "40b8d50a0e18464df36ee876328081e629671b3e5b7efd2a162ce80f8fd3f4eb"
    ),
    "correction/awake-3601/analyze": (
        "2d81c7258d49c58487dfb3bc14df7304791c993ae649be98d0400ac91872bb60"
    ),
    "correction/awake-3601/relationship": (
        "423b3f477c846e90e3b22ce08f9bfb13498335ddb9faaec23d1826b098add1d2"
    ),
    "correction/awake-3601/sleep": (
        "bec5481d9f24db31db1148aabdc9fda8a5271f0393f9bb39248273914dc8e7e0"
    ),
    "correction/awake-3601/sleep-selected": (
        "174da256ecff787f32c357507697718de574c6ce77a8ddc6d4704b95342ba822"
    ),
    "correction/awake-3601/daily": (
        "3fc265ed884e40bba3e4abb0c5441210b8469407359a91b223ccf02c32918d72"
    ),
    "correction/awake-3601/baseline-streams-paged/0": (
        "218410fd4623763710b7d9bdf4bd624f34811b27f96f4273515bd5fe30ba84d1"
    ),
    "correction/awake-3601/dashboard/board": (
        "200 24794d515186c0d0153d839308baa245b766fe346de473a76eae038cf5c2f3ff"
    ),
    "correction/awake-3601/dashboard/baseline": (
        "200 8cca7dab7e05dd1426ca1121f567f9f1dde51620d1444ca49c42ad799b3078d6"
    ),
    "correction/awake-3601/dashboard/baseline-displayed": (
        "200 8cca7dab7e05dd1426ca1121f567f9f1dde51620d1444ca49c42ad799b3078d6"
    ),
    "correction/awake-3601/dashboard/baseline-displayed/rows": '{"sleep_seconds":0}',
    "correction/awake-0/builds": "1 1 0 0",
    "correction/awake-0/derived_days": (
        "58 465a24204e1a24f6e878015d69d2d7d0dbeda72e976e7e27e58450edda8abb02"
    ),
    "correction/awake-0/proofs": (
        "1 a9fd72c8fcdcd4975cf7db25305d715c556c6bd5150291e994fe41a0b4a6752e"
    ),
    "correction/awake-0/storage_after_reads": (
        "83cb64ac74bcda2352bf94b85d3d168f2cb7c9a33fdca73495229dbf3ede82b2"
    ),
    "correction/awake-0/repeated": "True True",
    "correction/awake-0/cache/2026-08-04 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 2cb4b65f923d7ae181fc64fbbade048a7bc1bceb41c62ef5de08dfce409be727"
    ),
    "correction/awake-0/cache/2026-08-04 UTC source-daily/15:140a3cc134027b34 canonical": (
        "0bcd62766410594c17f0eed701a9c2833600ead601e26f42e4e3e649bd85af6d"
    ),
    "correction/awake-0/cache/2026-08-05 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 4ece53e61efd94d8cfe4ab10e297043a0cf778de6de03f4ec634ec37176d9571"
    ),
    "correction/awake-0/cache/2026-08-05 UTC source-daily/15:140a3cc134027b34 canonical": (
        "77268ac8a3c7bbcd6a265adf02b68bc77d30098a7667a6cb88eba0bf8bc15a16"
    ),
    "correction/awake-0/cache/2026-08-06 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 d206de4e4d7677ec68990c68fedc02c536b9b6fdc4fe34d5faa7cab3f72cb42f"
    ),
    "correction/awake-0/cache/2026-08-06 UTC source-daily/15:140a3cc134027b34 canonical": (
        "fb34be6f97458aaf13c3a79755f76ba4192553c9a614f4fe17353ceff041ec34"
    ),
    "correction/awake-0/cache/2026-08-07 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 a4071e363c72edd73758c7954388010cde483447533f446eb04b911ef6629166"
    ),
    "correction/awake-0/cache/2026-08-07 UTC source-daily/15:140a3cc134027b34 canonical": (
        "9ad1beec363bcb158a10229e6deeaf5a09d098af4d14c0a53a882c64aea12ad4"
    ),
    "correction/awake-0/cache/2026-08-08 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 3345e9c7f7350dbee433d82e79603769bbe2159e7e2b3d4f46fb1ec5afc725f7"
    ),
    "correction/awake-0/cache/2026-08-08 UTC source-daily/15:140a3cc134027b34 canonical": (
        "d774059c7c97cb6cdac29aa9c0c8cb1c144f702c2ce95d78bf0c80380e70246e"
    ),
    "correction/awake-0/cache/2026-08-09 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 3d06d1d893d26dcc8fb34647220554319507e43c36df51be239533f8504f74cc"
    ),
    "correction/awake-0/cache/2026-08-09 UTC source-daily/15:140a3cc134027b34 canonical": (
        "0178c4c7250ebef7d7ee719eb1a4b1570cd583cae8adcd040720ae3b1161c83b"
    ),
    "correction/awake-0/cache/2026-08-10 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 7f6d46302c05705f2e5e4f81c241f308e037c51bb4b2cedf62a46e354392b9e1"
    ),
    "correction/awake-0/cache/2026-08-10 UTC source-daily/15:140a3cc134027b34 canonical": (
        "5c5c3df9da8681a85ea7ffafb28babe703181e99266694f6be3b3f3d14389d13"
    ),
    "correction/awake-0/cache/2026-08-11 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 e19e5469ce5682f240231fa35e5e4c9141044e29033dc1651ceb5f10119b127d"
    ),
    "correction/awake-0/cache/2026-08-11 UTC source-daily/15:140a3cc134027b34 canonical": (
        "bd76e6e0f6c6e92b093662ea79ed412daa5a5ab007afcc0dbfac2560dfa64128"
    ),
    "correction/awake-0/cache/2026-08-12 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 3946fc7cd15f7bacd7b6be52065038dae7e02f3aaef3b28c6d1525e100de4b0f"
    ),
    "correction/awake-0/cache/2026-08-12 UTC source-daily/15:140a3cc134027b34 canonical": (
        "68ab1053f334cea64a56b2d7a42361562d48b18b0bb7714f434cdb5b01f607eb"
    ),
    "correction/awake-0/cache/2026-08-13 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 26df3c5083d0c5a97dd65bd0a9c30b7a458fe0de0872da991bcd71f012a9360e"
    ),
    "correction/awake-0/cache/2026-08-13 UTC source-daily/15:140a3cc134027b34 canonical": (
        "bbb4d22e974c831609d573e484e9f6cae265ef34152c915833267a601e4af56b"
    ),
    "correction/awake-0/cache/2026-08-14 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 2e7aabe6d488c4ff9a46c6cf2603a92002a93cf728463dba09d639c7028c6eb8"
    ),
    "correction/awake-0/cache/2026-08-14 UTC source-daily/15:140a3cc134027b34 canonical": (
        "ab083c03f2bebff797b5cac739dab3418db37af047c880f4d0f61301a1836cda"
    ),
    "correction/awake-0/cache/2026-08-15 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 634e417ed693dcf59deef4621eaa3e7f2607af13458edc52809880d3a033ad4a"
    ),
    "correction/awake-0/cache/2026-08-15 UTC source-daily/15:140a3cc134027b34 canonical": (
        "01d042cf09d7ef2459775997d0a6d89b8d96dee9beedfb17d7e303a1adcbf642"
    ),
    "correction/awake-0/cache/2026-08-16 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 eb47d713cb508624b46e730b838cbe6809500eaa259ed18181479e504799f074"
    ),
    "correction/awake-0/cache/2026-08-16 UTC source-daily/15:140a3cc134027b34 canonical": (
        "224229ef51a1f350414af046d7c2a5538803f78395fd0baa1d39f54d9cda11a8"
    ),
    "correction/awake-0/cache/2026-08-17 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 88a53627492a371c6b8c61a4e0f6f03573cc0883dcd9b4375a70dd768d3cfaff"
    ),
    "correction/awake-0/cache/2026-08-17 UTC source-daily/15:140a3cc134027b34 canonical": (
        "ba08fb5d258a080ec8208753ae0b16a7e4de38d53bb46eda8fc646e4bb11b9f7"
    ),
    "correction/awake-0/cache/2026-08-18 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 3ea9476361c67b88ce52efc20ad2e60bafdff92b6f2ff98e2c47a39631e2d0df"
    ),
    "correction/awake-0/cache/2026-08-18 UTC source-daily/15:140a3cc134027b34 canonical": (
        "be16763a14f51739f02220b1bd9c70f60366fd6b8f8483c02848abc2dfcb2734"
    ),
    "correction/awake-0/cache/2026-08-19 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 7f03fa0266bf3c0ce5ef44043f456c7446a98cebeeb9d0ac4b53ae84c3c1fe98"
    ),
    "correction/awake-0/cache/2026-08-19 UTC source-daily/15:140a3cc134027b34 canonical": (
        "e61aea34ccdfd43637c9f2dd83043cc7ec25ce59383c6a55a26fa3854c71848a"
    ),
    "correction/awake-0/cache/2026-08-20 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 0261da77bc2307767d68f10465cb874c44c3a37d48e4ebaeed6f32e3e3483c17"
    ),
    "correction/awake-0/cache/2026-08-20 UTC source-daily/15:140a3cc134027b34 canonical": (
        "0904f0f832e27745dd216b2f61bd8daca68cc29e454cedd0426fe2f535c6eca6"
    ),
    "correction/awake-0/cache/2026-08-21 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 503cde7bdf9b55e84c2c4515c5d8dcbe625cbd1d5664965ffb287ae8cff3f3ac"
    ),
    "correction/awake-0/cache/2026-08-21 UTC source-daily/15:140a3cc134027b34 canonical": (
        "2217af267ca532ee236f1dc167b07dea2d343d1c727af598e3728da45a18485a"
    ),
    "correction/awake-0/cache/2026-08-22 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 563bee97bd9e4a772264695040ee2d671ba6fd2b1d80fee2147b284d1a319517"
    ),
    "correction/awake-0/cache/2026-08-22 UTC source-daily/15:140a3cc134027b34 canonical": (
        "45a0cd9a52ee701a169968e683484dae5119a71d406fd1a7c41b1a442782441b"
    ),
    "correction/awake-0/cache/2026-08-23 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 d4f9050334f630aa0f16d96ac0d689e6490c2bdcb522ee70f95c3efad1a4d65b"
    ),
    "correction/awake-0/cache/2026-08-23 UTC source-daily/15:140a3cc134027b34 canonical": (
        "36c9b434a579438510dc7c7315632a7b6ef19188e95e68135743281a82c1f00d"
    ),
    "correction/awake-0/cache/2026-08-24 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 4a8727237401cdd6554ed0eae9a4a052905146a8cb3647431ed0c115e4f0b1f1"
    ),
    "correction/awake-0/cache/2026-08-24 UTC source-daily/15:140a3cc134027b34 canonical": (
        "9cd63260384b719c10803352bfd39218508000a24330b37cd401ddd366f74d1c"
    ),
    "correction/awake-0/cache/2026-08-25 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 4e43df3b69ea35ed251861aea90e20c3344679f137f296720326fb2734b44f5f"
    ),
    "correction/awake-0/cache/2026-08-25 UTC source-daily/15:140a3cc134027b34 canonical": (
        "7c73913d5aca6b97b1eb34402d43dcfa987b24ee0ccec7d7d9ddc3072de81a3f"
    ),
    "correction/awake-0/cache/2026-08-26 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 e7bb1333ba7be48961d3150c3f0c4caa4b47cfac1f3e3bba7c50e47f7c95f4a1"
    ),
    "correction/awake-0/cache/2026-08-26 UTC source-daily/15:140a3cc134027b34 canonical": (
        "f3932b3ee0a30c44afca925cfa5f2f32c248ee5e8d498e3813bc7a9b0fa77fbf"
    ),
    "correction/awake-0/cache/2026-08-27 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 1fbcf03a7efab1d9039e030a59057e86a37fc8033fc5f87f2fdfdf65f8417926"
    ),
    "correction/awake-0/cache/2026-08-27 UTC source-daily/15:140a3cc134027b34 canonical": (
        "b96ed074cfc0f114e361544b8186f7fe3c7488b371fe1bd719c88a83624eec53"
    ),
    "correction/awake-0/cache/2026-08-28 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 343f85f9af7c0e5f6c1052d2e7b0df88e608fa0b0b41d68b3890a7de26522ad4"
    ),
    "correction/awake-0/cache/2026-08-28 UTC source-daily/15:140a3cc134027b34 canonical": (
        "e189829c9ebed3120e94652c170aa0a85c973fd0b9f94225863962aa85326256"
    ),
    "correction/awake-0/cache/2026-08-29 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 034e5df6a058a06be5aa16bad112b68b20312b916798b28c8347cb31e3d0e5ef"
    ),
    "correction/awake-0/cache/2026-08-29 UTC source-daily/15:140a3cc134027b34 canonical": (
        "bd783604ead2bc8e9c1f0ac66df72dee5a0d9d0b1ef6116331e740d0d63be300"
    ),
    "correction/awake-0/cache/2026-08-30 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 bd38c264d2ab1ac8e4986d94e229d112291aeffe73aa6bbd115f35b184c75f00"
    ),
    "correction/awake-0/cache/2026-08-30 UTC source-daily/15:140a3cc134027b34 canonical": (
        "65e49db469a8cfdd99f89c9372d7461b6b0330b264a98251f42aee2aa2f450c3"
    ),
    "correction/awake-0/cache/2026-08-31 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 4adcd158ef5cf2385a4f32c6323061b3eaf8509f1d36ee91390661f72e4a812d"
    ),
    "correction/awake-0/cache/2026-08-31 UTC source-daily/15:140a3cc134027b34 canonical": (
        "b76d5be2d42a896cfc0db2d731d703a138e4daf48adcf525d71a7163b8ab6b33"
    ),
    "correction/awake-0/cache/2026-09-01 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 e32b629944760fc707abe18594d6f9455cbe7a0d4178a4b847bee8bc6dedbb95"
    ),
    "correction/awake-0/cache/2026-09-01 UTC source-daily/15:140a3cc134027b34 canonical": (
        "fbf657f944f9ab8643fdf9a5dd5b913c5f8507182ac256f423da096e680cd51b"
    ),
    "correction/awake-0/cache/2026-09-02 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 77500e10837ce8a4986d1fc3d6fbad58c4cfccf54764563d55ad131a391aa93d"
    ),
    "correction/awake-0/cache/2026-09-02 UTC source-daily/15:140a3cc134027b34 canonical": (
        "5178c926ad4eee93e1c1c0c7ac78008d4195118e8e0e4d94575e34d502731339"
    ),
    "correction/awake-0/cache/2026-09-03 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 838b9ebe8c2fc93c5ce5d9fa18c170e69be453fbb01b4966480878d419988d02"
    ),
    "correction/awake-0/cache/2026-09-03 UTC source-daily/15:140a3cc134027b34 canonical": (
        "68887e77e24b10d17c5abc2e8191b831b8822ed29995a1ddd2b0265ea9f99587"
    ),
    "correction/awake-0/cache/2026-09-04 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 93c9ec881cf40169a9e4aba81f84c36902b68699441dd3bee15aa4339bc04f88"
    ),
    "correction/awake-0/cache/2026-09-04 UTC source-daily/15:140a3cc134027b34 canonical": (
        "f5d237dd1de2b8fb98569c84c2c81a25831f6b8dc08c96e38ec17a9a6081e851"
    ),
    "correction/awake-0/cache/2026-09-05 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 4f2c96ed6f6cd0a55e7295695ad18d10c2928fe9d68e1fa5c3f2186f5e2ab2ff"
    ),
    "correction/awake-0/cache/2026-09-05 UTC source-daily/15:140a3cc134027b34 canonical": (
        "0d9b2b212086081d715b94426c8c22b7afb3fefb17fbb46961e038c632b5a476"
    ),
    "correction/awake-0/cache/2026-09-06 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 7f1e1dc30fa063047ed8bba2671bac2fbd7c7ba9008c014635196640ac707fd7"
    ),
    "correction/awake-0/cache/2026-09-06 UTC source-daily/15:140a3cc134027b34 canonical": (
        "38f4b27a90839d304dc96ec000d112a4a16a1159e392c9a8dc46409e8436fe4b"
    ),
    "correction/awake-0/cache/2026-09-07 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 5771a1349cc7bc9db429f26eab9e7eb9e1a0628ea1c503dbf8fd370051907257"
    ),
    "correction/awake-0/cache/2026-09-07 UTC source-daily/15:140a3cc134027b34 canonical": (
        "5dbc068ac5bf91eb46856a5e9abd7059dab5071c3fc15e6d8bbf9083f7087a72"
    ),
    "correction/awake-0/cache/2026-09-08 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 344c42bb6b19a80ad9d6ce121f220773095cd2c618a0a5418385f4a3f0089da8"
    ),
    "correction/awake-0/cache/2026-09-08 UTC source-daily/15:140a3cc134027b34 canonical": (
        "3f84a6e21374c9c4621063fdad746b4b6e0a68967c793963d531fb4e9c24183a"
    ),
    "correction/awake-0/cache/2026-09-09 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 74fc005c6a808d1b0d58d88b39a2d17fae51acd7bd2ac26ba7d08e2667b4bda4"
    ),
    "correction/awake-0/cache/2026-09-09 UTC source-daily/15:140a3cc134027b34 canonical": (
        "ff869571ccd9bbb1697c6a9a0157c91f748de121982d1a664da6bc8dc17e6834"
    ),
    "correction/awake-0/cache/2026-09-10 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 7919c6a693b55950f262582661bbbb50cb2f7509a2e971882b11673fd89e90f4"
    ),
    "correction/awake-0/cache/2026-09-10 UTC source-daily/15:140a3cc134027b34 canonical": (
        "6c8bc68b4652674ccd85d1525ff033e7e7269d5b1a0d9770ca0bde664e807475"
    ),
    "correction/awake-0/cache/2026-09-11 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 1a7061133f7775c0ac9faf3597c115832a6579b156b99a2eea1d45dd70d614c7"
    ),
    "correction/awake-0/cache/2026-09-11 UTC source-daily/15:140a3cc134027b34 canonical": (
        "59aca6b19f29fe406e0f3fc3202d9d1de0a6fb1de9a5fba7d6bc748fc65af6ce"
    ),
    "correction/awake-0/cache/2026-09-12 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 3d741e3b8630d59179b965fff7bb2e73d37401f851f5587dd1e9121170077e90"
    ),
    "correction/awake-0/cache/2026-09-12 UTC source-daily/15:140a3cc134027b34 canonical": (
        "a96287ce544f0252ee7dc9a93bd8f57bf2590f4ebe473d2b5f6fb0cf63bf61e5"
    ),
    "correction/awake-0/cache/2026-09-13 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 8795933dd71ea28a2ca61b07a65d187e96da629df3c127593ca6d84225ef0e3e"
    ),
    "correction/awake-0/cache/2026-09-13 UTC source-daily/15:140a3cc134027b34 canonical": (
        "9c08271fe50ccd9d218d43dfc403c675f18f790d9713733aa7c3e4b184e4d0e5"
    ),
    "correction/awake-0/cache/2026-09-14 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 6e6b55ab1583bd839ff679239fd021f129002d611a8cec75a4cd4a85d3a6cf8c"
    ),
    "correction/awake-0/cache/2026-09-14 UTC source-daily/15:140a3cc134027b34 canonical": (
        "922044fce934ae5afbf645c4698c373b921f81a8ef6181ceea0bebfbe2c25eaa"
    ),
    "correction/awake-0/cache/2026-09-15 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 ba8e3f4c937b4b98e0bc26281ff225fcbaebc593c7508feb886a0ccb306a3df0"
    ),
    "correction/awake-0/cache/2026-09-15 UTC source-daily/15:140a3cc134027b34 canonical": (
        "cf99c169c798a12f3c7849d2e28380f4bf395744a89b2fdb0cb58e6971573840"
    ),
    "correction/awake-0/cache/2026-09-16 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 8f8e60f30978c36e4e54731c475ec4fe373d0869bf29052c63287891f35f883e"
    ),
    "correction/awake-0/cache/2026-09-16 UTC source-daily/15:140a3cc134027b34 canonical": (
        "3c0834e072caafce63fbb9c096198b18c77e0ff0025ac91e5ce1d03531aab760"
    ),
    "correction/awake-0/cache/2026-09-17 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 6728695e4c2616ad8fd3eaac6426217877601c608a214341b4e8642995e301cd"
    ),
    "correction/awake-0/cache/2026-09-17 UTC source-daily/15:140a3cc134027b34 canonical": (
        "301ce9e0d9515d3b2000c90e583f68dccf41a8166c86ecd659f8c5b445ba33f9"
    ),
    "correction/awake-0/cache/2026-09-18 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 94e1c3c5d82383171f92df02742fd65aaf2ff7d1785648d80f20ca5b307632f7"
    ),
    "correction/awake-0/cache/2026-09-18 UTC source-daily/15:140a3cc134027b34 canonical": (
        "144e50131fb1ce85bf52db232cff23bac83ac83ef0e99460be490027c5c29627"
    ),
    "correction/awake-0/cache/2026-09-19 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 a5ba738b590d7b261cfac827759e7a768466af7f2113b8f8b8b1521ae892c340"
    ),
    "correction/awake-0/cache/2026-09-19 UTC source-daily/15:140a3cc134027b34 canonical": (
        "44f889afa9ea9f72218a7b0d025de5f21730dafc01970eca510122a9b213831e"
    ),
    "correction/awake-0/cache/2026-09-20 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 002d209d97007095214e8029a9e82b451208bbe4b38e05012b8d46a7715eed5b"
    ),
    "correction/awake-0/cache/2026-09-20 UTC source-daily/15:140a3cc134027b34 canonical": (
        "79e4fc11d85d8111d6a4f9b58d41d968189da45cf01e9aee1e29fdd16ca00c39"
    ),
    "correction/awake-0/cache/2026-09-21 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 279d7f7aae2deaede3353c5ac190e2a70a436d239f98d1388b7c32eda6a43fd5"
    ),
    "correction/awake-0/cache/2026-09-21 UTC source-daily/15:140a3cc134027b34 canonical": (
        "af1b5067e9fed7bb8cb65ebfc5b3f84d93db00aef09843462cf163926c9a1bf6"
    ),
    "correction/awake-0/cache/2026-09-22 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 3567161b270ecc311eb1c7e86a84acbdf774a800a1ef44aa70bc6230e148eae7"
    ),
    "correction/awake-0/cache/2026-09-22 UTC source-daily/15:140a3cc134027b34 canonical": (
        "c9c2341dfe5a1aa56531bee0d5b172f43a9db3f7787567793d7e59366fa13887"
    ),
    "correction/awake-0/cache/2026-09-23 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 ca0f6711c1bb2eca98911f9d288bf0092000051e9473421d2142254e830f42c2"
    ),
    "correction/awake-0/cache/2026-09-23 UTC source-daily/15:140a3cc134027b34 canonical": (
        "ecbb73b68f3bb2a7a44cd0a7ff7c01ebad4012eab8e2f2c42b2865bab7462814"
    ),
    "correction/awake-0/cache/2026-09-24 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 c33c7a70ba5067c1fd6b9ee3c10f9a2381c7a55ef9e6b666d125a934ab90260c"
    ),
    "correction/awake-0/cache/2026-09-24 UTC source-daily/15:140a3cc134027b34 canonical": (
        "44998c9c973c336e1ab3618ca14917e009d8842898bde40439e13984a44cdaa6"
    ),
    "correction/awake-0/cache/2026-09-25 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 6272b7dd6a57fedda463a88241e4037828c96c085c2995deac629269a8eeae22"
    ),
    "correction/awake-0/cache/2026-09-25 UTC source-daily/15:140a3cc134027b34 canonical": (
        "b6abf825460dbad7bc9a6c3f9921b0bfbdb1c78f1e65bbd2aa5916e4f9b8f264"
    ),
    "correction/awake-0/cache/2026-09-26 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 51442300e2de8c58280857fcbea67049c99b70c19b75d7f64960530fc243a116"
    ),
    "correction/awake-0/cache/2026-09-26 UTC source-daily/15:140a3cc134027b34 canonical": (
        "03a2bbe608d55b9b8db3959afcf5102278eeacf76c7bfa843bb978e23fccf9f0"
    ),
    "correction/awake-0/cache/2026-09-27 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 0d723c4742b6299883eb196a8e09345b5c5ed48835767be39b933b6201670a82"
    ),
    "correction/awake-0/cache/2026-09-27 UTC source-daily/15:140a3cc134027b34 canonical": (
        "5500e3a1ff201225863a5538fc53ab95155bc9cecf3d77a40bfb94fae16057fa"
    ),
    "correction/awake-0/cache/2026-09-28 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 632ab02f41f87b0124f44c46d140d2740dca59d3bd42e85e8c4806481d232872"
    ),
    "correction/awake-0/cache/2026-09-28 UTC source-daily/15:140a3cc134027b34 canonical": (
        "2c5f8f2d0e6228f9974cc98bfa7dd349c134b056466859394aaeb16c595442a0"
    ),
    "correction/awake-0/cache/2026-09-29 UTC source-daily/14": (
        "3 3 2 34209 9cd5950faa94a4bb2e3c983d013adcf9b6047777db795e60c3ff531eb803f9db"
    ),
    "correction/awake-0/cache/2026-09-29 UTC source-daily/14 canonical": (
        "a8fc2c8392ef8dcab675b56f724a9d7c285b7e37e6c6ed361c68c1a1f5f6a29b"
    ),
    "correction/awake-0/cache/2026-09-29 UTC source-daily/15:140a3cc134027b34": (
        "3 3 2 100588 2d1d4d629e1f0fc716984c95a82fe40f21602d3db74f7a2ac0958ad43611a4d3"
    ),
    "correction/awake-0/cache/2026-09-29 UTC source-daily/15:140a3cc134027b34 canonical": (
        "4e97c0e86ede289a18a904bfa2c045bff6a1f99322019a6e18f7a33a1c07439f"
    ),
    "correction/awake-0/package/True/checks/daily.jsonl": (
        "1da57a69337c7507a85f6e86fc511885ea2a40467f8f0eef8b2a3cd3d5c6e4e1"
    ),
    "correction/awake-0/package/False/checks/daily.jsonl": (
        "1da57a69337c7507a85f6e86fc511885ea2a40467f8f0eef8b2a3cd3d5c6e4e1"
    ),
    "correction/awake-0/baseline": (
        "52842c16e5958291bc0bcd662526d13b61513669ccd3aa20898fdf31ef0096b6"
    ),
    "correction/awake-0/baseline-streams": (
        "8f7cb7e338c4c49ece6439a27439a28e5d6fc4c29216eff8f98171ba4580146a"
    ),
    "correction/awake-0/baseline-selected": (
        "4d406998ac703b1ca3f403607e3a6e7e645b48174ae06998998d803bddcaf168"
    ),
    "correction/awake-0/baseline-selected-steps": (
        "40b8d50a0e18464df36ee876328081e629671b3e5b7efd2a162ce80f8fd3f4eb"
    ),
    "correction/awake-0/analyze": (
        "a630b51791af6805ed77a94e712a0b10a22e80fd8884d9b99c422378408d5627"
    ),
    "correction/awake-0/relationship": (
        "423b3f477c846e90e3b22ce08f9bfb13498335ddb9faaec23d1826b098add1d2"
    ),
    "correction/awake-0/sleep": "98bfe30dd6ce6f2c32dea5df9041c7afb54d02abd155ef2121ffe3907d3e8783",
    "correction/awake-0/sleep-selected": (
        "927550911a99819a8b7fa54adee561520f39d99539c0d4381e9e1da64ae27cb1"
    ),
    "correction/awake-0/daily": "e7c99cb5b6491427d3c33c65db11193d0516e0bc1d3247f3b7390030b2fed66f",
    # The parent's own full daily digests (before the count normalization): the
    # current reply with only the parent's summary counts restored must reproduce them.
    "correction/awake-3601/daily-full": (
        "907114686b2dcad99ff52af9481aa4ee2fd0ef19e660064dbadfc04975647180"
    ),
    "correction/awake-0/daily-full": (
        "9738a61aa98dd3de53b2a301db6a13759c82b28fcb5a32b41e826ecc4de1aeae"
    ),
    "correction/awake-0/baseline-streams-paged/0": (
        "8f7cb7e338c4c49ece6439a27439a28e5d6fc4c29216eff8f98171ba4580146a"
    ),
    "correction/awake-0/dashboard/board": (
        "200 cdb902b30e3af02ac09295df0929953ad137d7c08d1aa377ef30dd98b3f34553"
    ),
    "correction/awake-0/dashboard/baseline": (
        "200 ad380b70deeb863eef10f3547c4467d940ca14fa2ab6c88105ce8d1e7ab44a89"
    ),
    "correction/awake-0/dashboard/baseline-displayed": (
        "200 ad380b70deeb863eef10f3547c4467d940ca14fa2ab6c88105ce8d1e7ab44a89"
    ),
    "correction/awake-0/dashboard/baseline-displayed/rows": '{"sleep_seconds":0}',
}

POSTGRESQL = {
    "ordinary/only/builds": "1 1 0 0",
    "ordinary/only/derived_days": (
        "2 d8ed1c0c506f75f6225ad375ad64ac7b88a6d13cea6334d077a6c4fc46febcdb"
    ),
    "ordinary/only/proofs": "1 5398c96677de21d82b368a88391ddc9ae00aaf729510fa4469840e0aa5c41efa",
    "ordinary/only/storage_after_reads": (
        "1a12f2c53fde0c79adca030dab8ce00a271d2a8ca4808ce5ff1c427c455b79e0"
    ),
    "ordinary/only/repeated": "True True",
    "ordinary/only/cache/2026-09-29 UTC source-daily/14": (
        "1 1 1 1601 92e086f9c9f973d0aa5fe095837ac818c5763b9adca2affa9445c2f753bf1fd2"
    ),
    "ordinary/only/cache/2026-09-29 UTC source-daily/14 canonical": (
        "67ce008b1106e01fcbc79ffb9668a03cce92a1b2fbbc561c7fa80fb05b87aab4"
    ),
    "ordinary/only/cache/2026-09-29 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 4646 ea16f94339f55c72a4e9abc18db8392f973e7a1110748be1804c9ed2f577a84a"
    ),
    "ordinary/only/cache/2026-09-29 UTC source-daily/15:140a3cc134027b34 canonical": (
        "e03ca7a18682a6f92e5a7b20a4616c1153e9e0470852f9d844f179a714c8c9fa"
    ),
    "ordinary/only/package/True/checks/daily.jsonl": (
        "1082a435989b00ac2ff7fecc370cff27052678c766f7f256dd5fb56f962a5ebd"
    ),
    "ordinary/only/package/False/checks/daily.jsonl": (
        "1082a435989b00ac2ff7fecc370cff27052678c766f7f256dd5fb56f962a5ebd"
    ),
    "ordinary/only/baseline": "e1933d27b795df5a837377cc66b6adcce725b2c24c00076a2d1d55b1d12d7969",
    "ordinary/only/baseline-streams": (
        "68905fe58a7f6d64ff83b5d6bcd2f6f6072eb673131815584c1791cb006d8b3f"
    ),
    "ordinary/only/baseline-selected": (
        "55593d64e560a17d9dd5be3a8dc7336b259705c95e62f5e47d2ec21ea03a2cfe"
    ),
    "ordinary/only/baseline-selected-steps": (
        "d8c967ab7090449efa9caede7270ae4e119f2471256ce1abb272c88b146c3a42"
    ),
    "ordinary/only/analyze": "6b5783ba57086b40fac596d48d73d20a77365886b6f0378ec29845d83088c80e",
    "ordinary/only/relationship": (
        "dd89b2433c603129ee5b858a502c30e3a78ab91ee54eb85d56efde99c0a5e938"
    ),
    "ordinary/only/sleep": "3f518a17974daf345c970b2e1b3970d49b072f4a76f4102f4ccedd7563938bad",
    "ordinary/only/sleep-selected": (
        "7e32d337d2cd863f263d76ea9cfd601e09bfb9cf7cb94d9538da6d2d517497cd"
    ),
    "ordinary/only/daily": "c74a3cc5d8521963c218acaac3324a0f9b78176707d328e77fb662f7b004b1a9",
    "ordinary/only/baseline-streams-paged/0": (
        "9f84d20bb37d64d61f6a07f7717c296ff5051366b63fe709d6795a0610018ebc"
    ),
    "ordinary/only/baseline-streams-paged/1": (
        "2948cb590deed774c91be04568c0f06dacf1e727db3e945bf071c49de0639c5c"
    ),
    "ordinary/only/dashboard/board": (
        "200 7defa3759a9bb29d6981b963771b235d26b62ec2840f212ac9ee9fdcdee287e1"
    ),
    "ordinary/only/dashboard/baseline": (
        "200 ad76d056ac78c3f47a66053843be77bd5329076138e10f24b34645ebbbb8656d"
    ),
    "ordinary/only/dashboard/baseline-displayed": (
        "200 ad76d056ac78c3f47a66053843be77bd5329076138e10f24b34645ebbbb8656d"
    ),
    "ordinary/only/dashboard/baseline-displayed/rows": '{"resting_bpm":0,"steps":1}',
    "mixed/only/builds": "1 1 0 0",
    "mixed/only/derived_days": "2 8c0f331db2f4dfc5cb05ac7803b0f2b9a2d261ee0323df111994a9f9f1fe9843",
    "mixed/only/proofs": "1 ab31bea277edc6d22d86cb3301d6ef0efa65e0c6525439cfcdf6e6a4fbdec745",
    "mixed/only/storage_after_reads": (
        "c1aff5c2bf785b356598ca9859606c1502631b57cc2228c144f770aea60ff47a"
    ),
    "mixed/only/repeated": "True True",
    "mixed/only/cache/2026-09-29 UTC source-daily/14": (
        "1 1 1 3392 1e2d0c82a696c7a808c2f847aee7f70fba27d57d6a17417f8a8aa6a407b77d4b"
    ),
    "mixed/only/cache/2026-09-29 UTC source-daily/14 canonical": (
        "9613411a8ae82fc65b50ff1828b8ab6883733cf35c3fb485880d8dadc08798cc"
    ),
    "mixed/only/cache/2026-09-29 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 7675 399b09f7d733ca70b40257c05b4248c2b2c53dd3270617e72ff54b6ce2399753"
    ),
    "mixed/only/cache/2026-09-29 UTC source-daily/15:140a3cc134027b34 canonical": (
        "32801e0fd93d74253344c3ce72c4a2adaba22ac4e68766c069c79d2b42559ae3"
    ),
    "mixed/only/package/True/checks/daily.jsonl": (
        "37655fbdca220ea7dfce87951781dfe5bd8e6c2c3800c072bc6c4761c42c2090"
    ),
    "mixed/only/package/False/checks/daily.jsonl": (
        "37655fbdca220ea7dfce87951781dfe5bd8e6c2c3800c072bc6c4761c42c2090"
    ),
    "mixed/only/baseline": "4f47f891e805899daa2528bb05126091e34e029995cdcd9dad9a2cd31ec9d584",
    "mixed/only/baseline-streams": (
        "c86f51a02e5f7c47df4e06a496e77e9b6c09d9df580ff75a6187128b971bef78"
    ),
    "mixed/only/baseline-selected": (
        "e904def731cfe92c87697adc70f159a4e10c4fbfe541a8efa804890f799fdcf7"
    ),
    "mixed/only/baseline-selected-steps": (
        "235d0640a6ea85558c03ec41bf826972bfeb124cbd69665be66e56bb2503ef58"
    ),
    "mixed/only/analyze": "41c21db21fa52eff47b9164cb7aa74a31076b4c69815f1fc76776adbb2b242e5",
    "mixed/only/relationship": "83e02fcc2647f2ed9d2b576f7661271ec0e806d2c18da4fa6338dad818bbd6c6",
    "mixed/only/sleep": "45d0a0a2239c0e46d0d136a94cba82498c1be51242298928f581b9dc5663e60b",
    "mixed/only/sleep-selected": "7347967b8c0603a44495bd5821896197c32c39288b4d8fcb3fb4cc72950327c0",
    "mixed/only/daily": "8183fb37709b6bc748e1b37b0527564edc48c081de79a5588111299cc5e56739",
    "mixed/only/baseline-streams-paged/0": (
        "a7d970a9837b12a69d8d387a6ecb54750396f81eb004e71b3293d23e2a95fa99"
    ),
    "mixed/only/baseline-streams-paged/1": (
        "62d01ff1fa4949d0fb1f102b569ad4b172f5242706d2b9d2e2d86c066648ba59"
    ),
    "mixed/only/baseline-streams-paged/2": (
        "15eedba2b9f695e843357638540bade6bc4c1a30397d4f47be97fb01286c1723"
    ),
    "mixed/only/dashboard/board": (
        "200 4e4b16fee1e79e52cf220989948503657a1073f4348f8715074f42841fa6b442"
    ),
    "mixed/only/dashboard/baseline": (
        "200 cf5b27bda4a5f7caf44233dcad7999512f2c7d74d6d75f10e2bd5e2a22952e92"
    ),
    "mixed/only/dashboard/baseline-displayed": (
        "200 cf5b27bda4a5f7caf44233dcad7999512f2c7d74d6d75f10e2bd5e2a22952e92"
    ),
    "mixed/only/dashboard/baseline-displayed/rows": '{"resting_bpm":0,"sleep_seconds":1,"steps":2}',
    "neighbor/only/builds": "1 1 0 0",
    "neighbor/only/derived_days": (
        "2 cee2f1bb94714b1cd4f8b4b8788a7e8a68c5d5ef5c506831f2f144680ab52c7e"
    ),
    "neighbor/only/proofs": "1 a8ab55251710139b674cf1ff1c1f2e21ba9373091485c5212f509c1475244dbe",
    "neighbor/only/storage_after_reads": (
        "bc29d56ae1e258e97330df9707cf09247a15f333c18b30fed256a1ff950f1ed8"
    ),
    "neighbor/only/repeated": "True True",
    "neighbor/only/cache/2026-09-29 UTC source-daily/14": (
        "1 1 1 2631 a9e2d4072d3c1c8900a5ba9c1be3ff145b294ed856aa19ec92dbfc4b484dd9e0"
    ),
    "neighbor/only/cache/2026-09-29 UTC source-daily/14 canonical": (
        "da3c020c0837dd495df4530496d8544573469df70250ff7b428a802b4b6ce59d"
    ),
    "neighbor/only/cache/2026-09-29 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 6117 7a303cc5df68abde4f2bebdc2713b611dde9d6a3acc3936cda0b343351187722"
    ),
    "neighbor/only/cache/2026-09-29 UTC source-daily/15:140a3cc134027b34 canonical": (
        "13a260534a2b5264afce9ec4ed25eebdfc3598dd9753fa51b68f9239fa25b1b6"
    ),
    "neighbor/only/package/True/checks/daily.jsonl": (
        "6e542b2a370496540126992b2f7501eb65037c7db3a07bcff243e75340617446"
    ),
    "neighbor/only/package/False/checks/daily.jsonl": (
        "6e542b2a370496540126992b2f7501eb65037c7db3a07bcff243e75340617446"
    ),
    "neighbor/only/baseline": "ef3f35db597ec367f81a1757c1d0035494ba433b2fba1c1857e5b2623efdd1d8",
    "neighbor/only/baseline-streams": (
        "0dc9fc4109c1eeaf8f17d21bfd0ffeb62af1536d05f6d79cdcf86121bf0dc2aa"
    ),
    "neighbor/only/baseline-selected": (
        "39094eba5dc8457b08f22b09025930b25b1f1aa6a78ca97cd79168db502d423d"
    ),
    "neighbor/only/baseline-selected-steps": (
        "ce05c6a0ca7b97576298244d1388cc49373a70df8ebfa735f061baa601337a4a"
    ),
    "neighbor/only/analyze": "67d804cab5967a5f49414da58d49e015374feb71bfd5a9173c3ee57fcb357b9c",
    "neighbor/only/relationship": (
        "61c9b965f003aee73a350b1f090c696fed222c7a84ceb52a853baf2e7d12432d"
    ),
    "neighbor/only/sleep": "3f518a17974daf345c970b2e1b3970d49b072f4a76f4102f4ccedd7563938bad",
    "neighbor/only/sleep-selected": (
        "7e32d337d2cd863f263d76ea9cfd601e09bfb9cf7cb94d9538da6d2d517497cd"
    ),
    "neighbor/only/daily": "c9d695dd027d399c7ec294d0fc8588d1954e2b7b5fbda6b6d88db9c86af92b59",
    "neighbor/only/baseline-streams-paged/0": (
        "bd63bf81b0c143680d4a036bba7696c44ebc2676a4203aa50bd3c0b943bfa7f5"
    ),
    "neighbor/only/baseline-streams-paged/1": (
        "cb582e09ff75c5040fc58106f7f16d87bf01d6f055d49929c1502a082a7eca3d"
    ),
    "neighbor/only/baseline-streams-paged/2": (
        "463871acbfff57c5ac73c072d7280b8b04e9dba5209e8620e96ada9782e29448"
    ),
    "neighbor/only/dashboard/board": (
        "200 e64984ec8b0946cf6326b542212231d18bd5af9134efd94efc1e030d6f698934"
    ),
    "neighbor/only/dashboard/baseline": (
        "200 e17b7d1133995ed79c055ee4efaa7da46421481196ef733db66a9ace4eb23382"
    ),
    "neighbor/only/dashboard/baseline-displayed": (
        "200 e17b7d1133995ed79c055ee4efaa7da46421481196ef733db66a9ace4eb23382"
    ),
    "neighbor/only/dashboard/baseline-displayed/rows": '{"spo2":1,"steps":2}',
    "mixed-sleep/only/builds": "1 1 0 0",
    "mixed-sleep/only/derived_days": (
        "2 5214473ac20e482d48f48fddf4e8ccc0f51a69b82654cd7a3880192c551d87a7"
    ),
    "mixed-sleep/only/proofs": "1 08ef84925295cb6c0bb65a60be4605f72afc21f9b5a4c485feaf26ee9e6f0877",
    "mixed-sleep/only/storage_after_reads": (
        "0bc89889cb23f3410def706aac7f124f054d23a48b5078d79e3a601990b11879"
    ),
    "mixed-sleep/only/repeated": "True True",
    "mixed-sleep/only/cache/2026-09-29 UTC source-daily/14": (
        "1 1 1 3223 436d59417839028709bfbf7877ce7e45a1ecdc95f34507137b6462a322708adc"
    ),
    "mixed-sleep/only/cache/2026-09-29 UTC source-daily/14 canonical": (
        "e9a35f40bda1dbb911e745931671fd142c22f49ded1e32f071cabe15ff67c4a2"
    ),
    "mixed-sleep/only/cache/2026-09-29 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 7493 ebc788f1d69b93e806abdd9d2dcd6ca07498c97dfc551f0a01ab3e8734091607"
    ),
    "mixed-sleep/only/cache/2026-09-29 UTC source-daily/15:140a3cc134027b34 canonical": (
        "eba8dd190826da559af69264788d70b5462bd12c5e9525b9483ae80aa0d7d8b6"
    ),
    "mixed-sleep/only/package/True/checks/daily.jsonl": (
        "d1b1468e416fda2581a02d81e9e755c6041579d6478ca4585dcbf23d25b0acb0"
    ),
    "mixed-sleep/only/package/False/checks/daily.jsonl": (
        "d1b1468e416fda2581a02d81e9e755c6041579d6478ca4585dcbf23d25b0acb0"
    ),
    "mixed-sleep/only/baseline": "a10ab0458baedd0013e8f04d7d1e67f8255a3bbbdb1d65a483f345d3945722d9",
    "mixed-sleep/only/baseline-streams": (
        "ad2114afa943a303ffb9f9975e1414408132c757db47da2cf586fd6696554b19"
    ),
    "mixed-sleep/only/baseline-selected": (
        "099302dfdcbbb5ea2ee04b40630b80aaf033d82f0af226ad83bc2062d92d647e"
    ),
    "mixed-sleep/only/baseline-selected-steps": (
        "40b8d50a0e18464df36ee876328081e629671b3e5b7efd2a162ce80f8fd3f4eb"
    ),
    "mixed-sleep/only/analyze": "49bbadcd31360dd3f4b5cc092decf7d1291b257a156c308ea907fb631b572f44",
    "mixed-sleep/only/relationship": (
        "423b3f477c846e90e3b22ce08f9bfb13498335ddb9faaec23d1826b098add1d2"
    ),
    "mixed-sleep/only/sleep": "da5b2546f21f5e7e738b5bd653d3c2a92b973c37683722d2469153a84dac1509",
    "mixed-sleep/only/sleep-selected": (
        "1ac5c2d44f3ab5ebb95a6132977ce7b1194d34bc7be21c3ecc86c449f3dcd414"
    ),
    "mixed-sleep/only/daily": "ce6347958c04c618ca2ccd1b3557b2a7cf5a7f2abf453d9af9fdc2048e777292",
    "mixed-sleep/only/baseline-streams-paged/0": (
        "ad2114afa943a303ffb9f9975e1414408132c757db47da2cf586fd6696554b19"
    ),
    "mixed-sleep/only/dashboard/board": (
        "200 42dc74e48471981a1bb57caaa4c0bfdf7a70ae1495be6a904e42976f916f5d47"
    ),
    "mixed-sleep/only/dashboard/baseline": (
        "200 154465f15567c2310a5d2e81d8c35058687742016ba4c760e8842912b49cee5b"
    ),
    "mixed-sleep/only/dashboard/baseline-displayed": (
        "200 154465f15567c2310a5d2e81d8c35058687742016ba4c760e8842912b49cee5b"
    ),
    "mixed-sleep/only/dashboard/baseline-displayed/rows": '{"sleep_seconds":0}',
    "multi-day-steps/only/builds": "3 3 0 0",
    "multi-day-steps/only/derived_days": (
        "6 ef69d1d8e2ca1e5bd7789e68d6027f78fdf092f9b1b5f4aba822521b070b993c"
    ),
    "multi-day-steps/only/proofs": (
        "3 7b492ff52e63fab0cbb7113e1eb654c386b5654e5f5722bca46b705bf3dbfc4c"
    ),
    "multi-day-steps/only/storage_after_reads": (
        "7475962fc91057be568e34b76b154c461aa1a04c996a1bd6446f8287c0b551d8"
    ),
    "multi-day-steps/only/repeated": "True True",
    "multi-day-steps/only/cache/2026-09-28 UTC source-daily/14": (
        "1 1 1 983 9f26d5cd49c1bfe1b35f3bf9fa2c93fd0c628e5b4c7f16cf2c1611e15009d0d7"
    ),
    "multi-day-steps/only/cache/2026-09-28 UTC source-daily/14 canonical": (
        "ecc3ff0088b05d52c9d5f8ee58bb5930114a647396574316d4f97b3b2a492e63"
    ),
    "multi-day-steps/only/cache/2026-09-28 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 3619 bebe24063fd85b58372e56bbd9f765d510b4b4fbad598f9d8c130feaced6cf30"
    ),
    "multi-day-steps/only/cache/2026-09-28 UTC source-daily/15:140a3cc134027b34 canonical": (
        "0a521f421e3c334ecf3a2879bd3a3f29b268a64bd7dfb466403e609fbd9ac3bf"
    ),
    "multi-day-steps/only/cache/2026-09-29 UTC source-daily/14": (
        "1 1 1 1511 f524bd53d5df07dc83b65192252e97a5db8672256152285824db81ab34c945e0"
    ),
    "multi-day-steps/only/cache/2026-09-29 UTC source-daily/14 canonical": (
        "5420967049c8e8c9a39bc6be6dfd55589f540f5c35944b5d91e945b3c4ac8997"
    ),
    "multi-day-steps/only/cache/2026-09-29 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 4810 c7b10ca8e8132116d4c567b26b82e88649a68f75d0bdf2460e7453a5b2f0f366"
    ),
    "multi-day-steps/only/cache/2026-09-29 UTC source-daily/15:140a3cc134027b34 canonical": (
        "6bcd9d158e82c2621c29a24b5945035521e381fb054a94e6b36975059230822f"
    ),
    "multi-day-steps/only/cache/2026-09-30 UTC source-daily/14": (
        "1 1 1 982 a1aeac65339779321e731e2091c5d9a30c9ee5019e4e9ae149c4a87ab6971714"
    ),
    "multi-day-steps/only/cache/2026-09-30 UTC source-daily/14 canonical": (
        "285027ea58a05bb7d7a6e322653cac743b26c20176f0709bd2ac4e9284bd2e49"
    ),
    "multi-day-steps/only/cache/2026-09-30 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 3618 8b1cde373e10a9b2a34e3d956c31f420984eb4bad735d7bc56117c127314c0b5"
    ),
    "multi-day-steps/only/cache/2026-09-30 UTC source-daily/15:140a3cc134027b34 canonical": (
        "1388c7bb982359aafdf1f7adf17e8e357d37ce7534eb7bb930120cf14743bb3b"
    ),
    "multi-day-steps/only/package/True/checks/daily.jsonl": (
        "7507b77992ef702b03b6d331485a2665c68f44947b5ffab12ba7ea61f84c67ea"
    ),
    "multi-day-steps/only/package/False/checks/daily.jsonl": (
        "7507b77992ef702b03b6d331485a2665c68f44947b5ffab12ba7ea61f84c67ea"
    ),
    "multi-day-steps/only/baseline": (
        "d24c76ec34e8bf7b80f6cc028f3a827b6f5b6d0d7b7047269b1844b42bcee11e"
    ),
    "multi-day-steps/only/baseline-streams": (
        "01736b1eb46bd1080f4c4d9efb555d9726de08e87346e857d3b4e3d7fccf19d8"
    ),
    "multi-day-steps/only/baseline-selected": (
        "3efd40cdbd8fb15ba40bf4d48740b73f3ac05552031405ca37f3faf9b40de99d"
    ),
    "multi-day-steps/only/baseline-selected-steps": (
        "3efd40cdbd8fb15ba40bf4d48740b73f3ac05552031405ca37f3faf9b40de99d"
    ),
    "multi-day-steps/only/analyze": (
        "dabcd0941cf8034013ebacee3c0bb5ca7edafe76300c744449eb9e722d4b1b0a"
    ),
    "multi-day-steps/only/relationship": (
        "9c2a9f31cd7e12ed826a3621025c08203c62f8ba5d2e8fb8a627917536e21da3"
    ),
    "multi-day-steps/only/sleep": (
        "56370fd3793a94de789d9561c3ff1873b2f72697cd79e74f7d269947d86e04d7"
    ),
    "multi-day-steps/only/sleep-selected": (
        "ea3b7b974cbfe24146ecd05706fbe8ab39702e6f5ccd4d8f5e0852643ba46fd1"
    ),
    "multi-day-steps/only/daily": (
        "f71a456ae19b91df220beb63fc52bd493edf11286b7558e5a55da7b653e8134e"
    ),
    "multi-day-steps/only/baseline-streams-paged/0": (
        "5cc7561b4ae20213671d370431d89411d5d5b889300650a1b7f32384de316ec5"
    ),
    "multi-day-steps/only/baseline-streams-paged/1": (
        "b843c58ad6589d00900adef2ee04446c2951bd53a8df500a92dd89ca2629ccf4"
    ),
    "multi-day-steps/only/baseline-streams-paged/2": (
        "a0987b7f7d52fdf72e9aa037c9aafb62e442e7a97d2700c2f0620d4998ec151d"
    ),
    "multi-day-steps/only/dashboard/board": (
        "200 a79454ca33e39b838795d9a2dbe050a786021b2669079a06d7659fbde7b80118"
    ),
    "multi-day-steps/only/dashboard/baseline": (
        "200 9eba804828825e45ef2a82f5d391c3a82ee6e3c1077b8a3b71dae15a75a77263"
    ),
    "multi-day-steps/only/dashboard/baseline-displayed": (
        "200 9eba804828825e45ef2a82f5d391c3a82ee6e3c1077b8a3b71dae15a75a77263"
    ),
    "multi-day-steps/only/dashboard/baseline-displayed/rows": '{"steps":0}',
    "sixty-five/only/builds": "1 1 0 0",
    "sixty-five/only/derived_days": (
        "2 c0ead4bb97f8bd123e761fb9caf7b7f9df1a653d4fbefc044c94a9a7cd67411c"
    ),
    "sixty-five/only/proofs": "1 c7df7843faa954235eb68cc4658d262f9f6eb2feedac18504f9f5112d0c1d9bd",
    "sixty-five/only/storage_after_reads": (
        "f160b798457eb57724521be6d26509a24a7e4a390163afa578c29eebbaa86eac"
    ),
    "sixty-five/only/repeated": "True True",
    "sixty-five/only/cache/2026-09-29 UTC source-daily/14": (
        "1 1 1 18083 196225025c6634bf136e7ed6684b221832f8f7e8a7b338c02e06f13c7165030b"
    ),
    "sixty-five/only/cache/2026-09-29 UTC source-daily/14 canonical": (
        "429f5a8db77e683b7dfc36a1946f73db6bde0c8ca7192f63c0fe7b2846b55ba0"
    ),
    "sixty-five/only/cache/2026-09-29 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 42006 96d11173d5b891a77487cb474ff06ed3fe969d616ea134c3d09a79e8c227cdff"
    ),
    "sixty-five/only/cache/2026-09-29 UTC source-daily/15:140a3cc134027b34 canonical": (
        "3855491c7c867877bf7c116e01040d1561dd5f5d850750af18ed28464470733f"
    ),
    "sixty-five/only/package/True/checks/daily.jsonl": (
        "b5ee070f0b3aca726175e9451498480e0d4197d9ccc8a391d7d39f3db6683d2a"
    ),
    "sixty-five/only/package/False/checks/daily.jsonl": (
        "b5ee070f0b3aca726175e9451498480e0d4197d9ccc8a391d7d39f3db6683d2a"
    ),
    "sixty-five/only/baseline": "f88583e1571409533a7349095e7ad2aa632fccb649ab76417ab02b14b1a50e37",
    "sixty-five/only/baseline-streams": (
        "9bbcdd402a517ad9f73450f5ecb23d6bb3c3123d36df9c1e8d89ed454b29fe83"
    ),
    "sixty-five/only/baseline-selected": (
        "707e46a4eae2cfa3a0533437ee50b0b5a74c14f2c96030edf11692411c2af3db"
    ),
    "sixty-five/only/baseline-selected-steps": (
        "707e46a4eae2cfa3a0533437ee50b0b5a74c14f2c96030edf11692411c2af3db"
    ),
    "sixty-five/only/analyze": "5520cf68b9d9954f83d34f1057f969e1ef1f0899e074fe0383c7c820e61246e8",
    "sixty-five/only/relationship": (
        "d02e888e35ce9b02bad9fff303d04708fac795872b6b078d6bdf59f3f72a1c08"
    ),
    "sixty-five/only/sleep": "3f518a17974daf345c970b2e1b3970d49b072f4a76f4102f4ccedd7563938bad",
    "sixty-five/only/sleep-selected": (
        "7e32d337d2cd863f263d76ea9cfd601e09bfb9cf7cb94d9538da6d2d517497cd"
    ),
    "sixty-five/only/daily": "aa53ce04288189f11557a98423114356d93ea9b1944b82f25542921a1424f190",
    "sixty-five/only/baseline-streams-paged/0": (
        "9bbcdd402a517ad9f73450f5ecb23d6bb3c3123d36df9c1e8d89ed454b29fe83"
    ),
    "sixty-five/only/dashboard/board": (
        "200 4a9122971d17ab22b329a49d1ad3e20fa33f395fd5083d41aeac4c7466ac6bf9"
    ),
    "sixty-five/only/dashboard/baseline": (
        "200 b9631572d51135181080200f063acf8197a0d7b21df459890ec07c10806699ab"
    ),
    "sixty-five/only/dashboard/baseline-displayed": (
        "200 81849337657b618b7ef293d7a151147910ad53f7b3b5bf10566f65798e9949ac"
    ),
    "sixty-five/only/dashboard/baseline-displayed/rows": "{}",
    "three-providers/only/builds": "5 5 0 0",
    "three-providers/only/derived_days": (
        "10 31554fd40e14d23d313656c6e08bd3cefdf0e87754dbfe366acd51913aa39150"
    ),
    "three-providers/only/proofs": (
        "3 4132d4453048c86374aad621ae41cf647516e6341bf9119bf4996b80741b8317"
    ),
    "three-providers/only/storage_after_reads": (
        "1fc86726a66d8f07673f99bbc129d790e1d9715bd905c2fafa7f4b0068c06ff5"
    ),
    "three-providers/only/repeated": "True True",
    "three-providers/only/cache/2026-09-28 UTC source-daily/14": (
        "1 1 1 1054 f039c1854b5a7a93cee7535cedddb8eb3ec24df7b4f5cf808099bfc56f05ce50"
    ),
    "three-providers/only/cache/2026-09-28 UTC source-daily/14 canonical": (
        "228b926dfbe6632fad41936ea96a18966db3b8600909a31634a615a35bb903bd"
    ),
    "three-providers/only/cache/2026-09-28 UTC source-daily/15:8e61a925561fa685": (
        "1 1 1 3517 05f28355f962c7c13be5ad66640958ecbaa4e4d46540f882c7cfc8838e2c5c7a"
    ),
    "three-providers/only/cache/2026-09-28 UTC source-daily/15:8e61a925561fa685 canonical": (
        "fd20ba384bbdb48111bbb79dad5c3553beceacd761502c8bcc39a5707fe4fff8"
    ),
    "three-providers/only/cache/2026-09-29 UTC source-daily/14": (
        "1 1 1 918 4873ac453a6e3f6468904f0585a87a95ab729b8de908a0a52522b9700225e1c1"
    ),
    "three-providers/only/cache/2026-09-29 UTC source-daily/14 canonical": (
        "16776c97f379b4b3bc3ee2672f6bef494eaf73d94b6ddeeee3beff20c0ee52ca"
    ),
    "three-providers/only/cache/2026-09-29 UTC source-daily/15:8e61a925561fa685": (
        "1 1 1 5901 7e49990f1661b2e37caca397fe030a88637be4efada362fbb089f93608805fbc"
    ),
    "three-providers/only/cache/2026-09-29 UTC source-daily/15:8e61a925561fa685 canonical": (
        "61a35f9c88530d9236278a04d0be1e106e24a7785601d792cbbac187c903a021"
    ),
    "three-providers/only/cache/2026-09-30 UTC source-daily/14": (
        "1 1 1 1054 20454731926653fa0156a9a32e29159c1e32d190473fdd3ccbed259b8dbb52ca"
    ),
    "three-providers/only/cache/2026-09-30 UTC source-daily/14 canonical": (
        "e513df4671ef2f7536954b0adca7bda1fef5b72ec196ceaab1d6ab6844411500"
    ),
    "three-providers/only/cache/2026-09-30 UTC source-daily/15:8e61a925561fa685": (
        "1 1 1 5888 a54628ad22c1f9adddeb3b365a97a59c0315cf27163f0600cc9357fd4011edc9"
    ),
    "three-providers/only/cache/2026-09-30 UTC source-daily/15:8e61a925561fa685 canonical": (
        "0307e651456406b41c7a933cf67a661dc99d83c9c483abb2a9fb41a650e60c71"
    ),
    "three-providers/only/cache/2026-10-01 UTC source-daily/14": (
        "1 1 1 1054 952e30fae1be34d292152d1dccaaf398e5dd4ac88744178a2f1ac595a3c6976b"
    ),
    "three-providers/only/cache/2026-10-01 UTC source-daily/14 canonical": (
        "f75827de698d7ce0d4829ba2a74209666a1d87068f19b8b317b07992b033bdcb"
    ),
    "three-providers/only/cache/2026-10-01 UTC source-daily/15:8e61a925561fa685": (
        "1 1 1 4682 260dc7056d999dc83212d4d4e5b3f594d7d3a9fce5e2043865e365eefb28734a"
    ),
    "three-providers/only/cache/2026-10-01 UTC source-daily/15:8e61a925561fa685 canonical": (
        "0fcd3ed289d5d728a104a887e0d6d050182254f676bef18ea5b435972bd2185f"
    ),
    "three-providers/only/cache/2026-10-02 UTC source-daily/14": (
        "1 1 1 1054 c37c90c403450fa7f680319d8d0a61eb2f5a8b66222f15abed85bdd3b69778f6"
    ),
    "three-providers/only/cache/2026-10-02 UTC source-daily/14 canonical": (
        "518febd275a3376ebd98811189287e0a9ebd2c305ebcb40c780430bc4d98b751"
    ),
    "three-providers/only/cache/2026-10-02 UTC source-daily/15:8e61a925561fa685": (
        "1 1 1 3517 d64ee822278167450afe20a0f2a61322d46eadab42f1d3573c9382d63254c8c7"
    ),
    "three-providers/only/cache/2026-10-02 UTC source-daily/15:8e61a925561fa685 canonical": (
        "790c03f25097f202b7e14db1a2c8943418d4e4d4bb66bf108accd32c7971556f"
    ),
    "three-providers/only/package/True/checks/daily.jsonl": (
        "9d46aa70e2c1de7960280b3c7fe071d79c4c9c3a85d3ca0c2fee81c6dab0644e"
    ),
    "three-providers/only/package/False/checks/daily.jsonl": (
        "9d46aa70e2c1de7960280b3c7fe071d79c4c9c3a85d3ca0c2fee81c6dab0644e"
    ),
    "three-providers/only/baseline": (
        "bc524014dfb7169c44eccd7bcad069a136521e6c9dfc5576e1a45efde5099169"
    ),
    "three-providers/only/baseline-streams": (
        "7557a679053f475f4ae1a1930c91c000c2466129c230c3026b38a36aeae9a7bd"
    ),
    "three-providers/only/baseline-selected": (
        "1368757b70587be560e8a04bc8244c03bdab1316133132af572a1758e15c8469"
    ),
    "three-providers/only/baseline-selected-steps": (
        "0eb91b2ffe2553b0704b77921601640021699743517a050608d0413dd27da961"
    ),
    "three-providers/only/analyze": (
        "62ce55eaec43b5504555c93088d5d5d8efbcdc030228370c5cf812eb59bd8b29"
    ),
    "three-providers/only/relationship": (
        "41f266b771430eeaf6fbe8b680f19ad8952597d2aeddddfc2674c35ca15365bb"
    ),
    "three-providers/only/sleep": (
        "c44cae890de84924137ed6d33cdd3dc20062ea9cb8ed06839a5d0074c9b10826"
    ),
    "three-providers/only/sleep-selected": (
        "44f7dd6baf3ae437e87ab47acf386277c7705506978e63c68a5bd7b566d6fbb6"
    ),
    "three-providers/only/daily": (
        "cd708184b097423aa5a180ea09510a917191b887ab147d98b2849d50a2367277"
    ),
    "three-providers/only/baseline-streams-paged/0": (
        "639f51448c82687626c122c54c14380db058a57564297299a1b1008796bfa16a"
    ),
    "three-providers/only/baseline-streams-paged/1": (
        "16a3dfa5802781b08010a12619c002071f7b27fcd12c6ea6b9b9006fcfaf3c36"
    ),
    "three-providers/only/baseline-streams-paged/2": (
        "c2cb2d50214238947df2bd5a4f993b05858e62ce687d77f377400876cb2529b2"
    ),
    "three-providers/only/baseline-streams-paged/3": (
        "7349957bc57ec8c9a0c4da958b04e6542efb24b4b974b2a5bdda0d9a8eda074b"
    ),
    "three-providers/only/baseline-streams-paged/4": (
        "60a5fc473fc20eebde4493058af65f5706cb56e158ca5514b795035736313724"
    ),
    "three-providers/only/baseline-streams-paged/5": (
        "92b84705abae4db02d9dda8d9b327727b59caee3c422e71ea6568a811f4d9c39"
    ),
    "three-providers/only/baseline-streams-paged/6": (
        "c9525e7371acaae34e41b7059adf98a7c2fe667ca5f7d7f4b7d55723e8fbe569"
    ),
    "three-providers/only/baseline-streams-paged/7": (
        "73792ebb44176fa31d1f74c44cf7a83d4b36d8d462aadfe70c3d84c0e3a46f2b"
    ),
    "three-providers/only/baseline-streams-paged/8": (
        "6640ba0200164a1d7f7543df524b824af9282b1f05495b2f239da538bea038b4"
    ),
    "three-providers/only/baseline-streams-paged/9": (
        "96c227e6d02485a7bea52052324f766aadaffe88c1e52304ba0405f557ad50b9"
    ),
    "three-providers/only/dashboard/board": (
        "200 8f6a7248c2c8a0b6fc01d8b67370511cc624719837ce844236caa6de61bbfd7e"
    ),
    "three-providers/only/dashboard/baseline": (
        "200 cc6aceb3e595ab384c706325dbf9fc829215083beba7dae8031439e15a2efa3b"
    ),
    "correction/awake-3601/builds": "1 1 0 0",
    "correction/awake-3601/derived_days": (
        "2 9296e36e1134352788c9281156399c89b9684a26474fc658583d5562c80300bf"
    ),
    "correction/awake-3601/proofs": (
        "1 7c3fb065c206c58e41e96abbd5f7b1e889d357eb1b7e423a0d4c1eaab9339537"
    ),
    "correction/awake-3601/storage_after_reads": (
        "dde598dcac53df18826475903ac676f732709991a3812c40d2e605ffff7aa0a5"
    ),
    "correction/awake-3601/repeated": "True True",
    "correction/awake-3601/cache/2026-09-29 UTC source-daily/14": (
        "1 1 1 34278 0d63e4eb4db34e4f0a853433b69256c620d8fa5edc3f2b338692fb91e9ffd5e4"
    ),
    "correction/awake-3601/cache/2026-09-29 UTC source-daily/14 canonical": (
        "fdbdd62113fc072e2c0198c46332e55dd407ced50d6d9c11ffde766e8d5ada95"
    ),
    "correction/awake-3601/cache/2026-09-29 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 100038 aac7a57850e294de240589095d09417e1aebdd52ab9667d2fc7c6c75b098fe3f"
    ),
    "correction/awake-3601/cache/2026-09-29 UTC source-daily/15:140a3cc134027b34 canonical": (
        "ad475088d8f9b4f9c8c5394538ee94f57e7d6ab967c5a11213bcca997a72bf8d"
    ),
    "correction/awake-3601/package/True/checks/daily.jsonl": (
        "b5ccdf6850b22ec98ab34d1bbff1779764e7bd16995d147800fdf2a1297a6a3e"
    ),
    "correction/awake-3601/package/False/checks/daily.jsonl": (
        "b5ccdf6850b22ec98ab34d1bbff1779764e7bd16995d147800fdf2a1297a6a3e"
    ),
    "correction/awake-3601/baseline": (
        "fafd32115830ad481b860ba9f52889808ea0459721fdd9298df590a86e7cb22b"
    ),
    "correction/awake-3601/baseline-streams": (
        "218410fd4623763710b7d9bdf4bd624f34811b27f96f4273515bd5fe30ba84d1"
    ),
    "correction/awake-3601/baseline-selected": (
        "bd547937836a07f8bf3cea69b50ab9a65ce9238264a4efeaa20b1f3ba9d26b9a"
    ),
    "correction/awake-3601/baseline-selected-steps": (
        "40b8d50a0e18464df36ee876328081e629671b3e5b7efd2a162ce80f8fd3f4eb"
    ),
    "correction/awake-3601/analyze": (
        "2d81c7258d49c58487dfb3bc14df7304791c993ae649be98d0400ac91872bb60"
    ),
    "correction/awake-3601/relationship": (
        "423b3f477c846e90e3b22ce08f9bfb13498335ddb9faaec23d1826b098add1d2"
    ),
    "correction/awake-3601/sleep": (
        "bec5481d9f24db31db1148aabdc9fda8a5271f0393f9bb39248273914dc8e7e0"
    ),
    "correction/awake-3601/sleep-selected": (
        "174da256ecff787f32c357507697718de574c6ce77a8ddc6d4704b95342ba822"
    ),
    "correction/awake-3601/daily": (
        "3fc265ed884e40bba3e4abb0c5441210b8469407359a91b223ccf02c32918d72"
    ),
    "correction/awake-3601/baseline-streams-paged/0": (
        "218410fd4623763710b7d9bdf4bd624f34811b27f96f4273515bd5fe30ba84d1"
    ),
    "correction/awake-3601/dashboard/board": (
        "200 24794d515186c0d0153d839308baa245b766fe346de473a76eae038cf5c2f3ff"
    ),
    "correction/awake-3601/dashboard/baseline": (
        "200 8cca7dab7e05dd1426ca1121f567f9f1dde51620d1444ca49c42ad799b3078d6"
    ),
    "correction/awake-3601/dashboard/baseline-displayed": (
        "200 8cca7dab7e05dd1426ca1121f567f9f1dde51620d1444ca49c42ad799b3078d6"
    ),
    "correction/awake-3601/dashboard/baseline-displayed/rows": '{"sleep_seconds":0}',
    "correction/awake-0/builds": "1 1 0 0",
    "correction/awake-0/derived_days": (
        "58 6f602802f54f723e9f72014a8e17858ed045ebbb375b2dcb785d61345b657fce"
    ),
    "correction/awake-0/proofs": (
        "1 a9fd72c8fcdcd4975cf7db25305d715c556c6bd5150291e994fe41a0b4a6752e"
    ),
    "correction/awake-0/storage_after_reads": (
        "6072f21cc4a3cd0155a41a40fe152cdd0c97dcf00d0057729215bea81a19ffa1"
    ),
    "correction/awake-0/repeated": "True True",
    "correction/awake-0/cache/2026-08-04 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 2cb4b65f923d7ae181fc64fbbade048a7bc1bceb41c62ef5de08dfce409be727"
    ),
    "correction/awake-0/cache/2026-08-04 UTC source-daily/15:140a3cc134027b34 canonical": (
        "0bcd62766410594c17f0eed701a9c2833600ead601e26f42e4e3e649bd85af6d"
    ),
    "correction/awake-0/cache/2026-08-05 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 4ece53e61efd94d8cfe4ab10e297043a0cf778de6de03f4ec634ec37176d9571"
    ),
    "correction/awake-0/cache/2026-08-05 UTC source-daily/15:140a3cc134027b34 canonical": (
        "77268ac8a3c7bbcd6a265adf02b68bc77d30098a7667a6cb88eba0bf8bc15a16"
    ),
    "correction/awake-0/cache/2026-08-06 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 d206de4e4d7677ec68990c68fedc02c536b9b6fdc4fe34d5faa7cab3f72cb42f"
    ),
    "correction/awake-0/cache/2026-08-06 UTC source-daily/15:140a3cc134027b34 canonical": (
        "fb34be6f97458aaf13c3a79755f76ba4192553c9a614f4fe17353ceff041ec34"
    ),
    "correction/awake-0/cache/2026-08-07 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 a4071e363c72edd73758c7954388010cde483447533f446eb04b911ef6629166"
    ),
    "correction/awake-0/cache/2026-08-07 UTC source-daily/15:140a3cc134027b34 canonical": (
        "9ad1beec363bcb158a10229e6deeaf5a09d098af4d14c0a53a882c64aea12ad4"
    ),
    "correction/awake-0/cache/2026-08-08 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 3345e9c7f7350dbee433d82e79603769bbe2159e7e2b3d4f46fb1ec5afc725f7"
    ),
    "correction/awake-0/cache/2026-08-08 UTC source-daily/15:140a3cc134027b34 canonical": (
        "d774059c7c97cb6cdac29aa9c0c8cb1c144f702c2ce95d78bf0c80380e70246e"
    ),
    "correction/awake-0/cache/2026-08-09 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 3d06d1d893d26dcc8fb34647220554319507e43c36df51be239533f8504f74cc"
    ),
    "correction/awake-0/cache/2026-08-09 UTC source-daily/15:140a3cc134027b34 canonical": (
        "0178c4c7250ebef7d7ee719eb1a4b1570cd583cae8adcd040720ae3b1161c83b"
    ),
    "correction/awake-0/cache/2026-08-10 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 7f6d46302c05705f2e5e4f81c241f308e037c51bb4b2cedf62a46e354392b9e1"
    ),
    "correction/awake-0/cache/2026-08-10 UTC source-daily/15:140a3cc134027b34 canonical": (
        "5c5c3df9da8681a85ea7ffafb28babe703181e99266694f6be3b3f3d14389d13"
    ),
    "correction/awake-0/cache/2026-08-11 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 e19e5469ce5682f240231fa35e5e4c9141044e29033dc1651ceb5f10119b127d"
    ),
    "correction/awake-0/cache/2026-08-11 UTC source-daily/15:140a3cc134027b34 canonical": (
        "bd76e6e0f6c6e92b093662ea79ed412daa5a5ab007afcc0dbfac2560dfa64128"
    ),
    "correction/awake-0/cache/2026-08-12 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 3946fc7cd15f7bacd7b6be52065038dae7e02f3aaef3b28c6d1525e100de4b0f"
    ),
    "correction/awake-0/cache/2026-08-12 UTC source-daily/15:140a3cc134027b34 canonical": (
        "68ab1053f334cea64a56b2d7a42361562d48b18b0bb7714f434cdb5b01f607eb"
    ),
    "correction/awake-0/cache/2026-08-13 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 26df3c5083d0c5a97dd65bd0a9c30b7a458fe0de0872da991bcd71f012a9360e"
    ),
    "correction/awake-0/cache/2026-08-13 UTC source-daily/15:140a3cc134027b34 canonical": (
        "bbb4d22e974c831609d573e484e9f6cae265ef34152c915833267a601e4af56b"
    ),
    "correction/awake-0/cache/2026-08-14 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 2e7aabe6d488c4ff9a46c6cf2603a92002a93cf728463dba09d639c7028c6eb8"
    ),
    "correction/awake-0/cache/2026-08-14 UTC source-daily/15:140a3cc134027b34 canonical": (
        "ab083c03f2bebff797b5cac739dab3418db37af047c880f4d0f61301a1836cda"
    ),
    "correction/awake-0/cache/2026-08-15 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 634e417ed693dcf59deef4621eaa3e7f2607af13458edc52809880d3a033ad4a"
    ),
    "correction/awake-0/cache/2026-08-15 UTC source-daily/15:140a3cc134027b34 canonical": (
        "01d042cf09d7ef2459775997d0a6d89b8d96dee9beedfb17d7e303a1adcbf642"
    ),
    "correction/awake-0/cache/2026-08-16 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 eb47d713cb508624b46e730b838cbe6809500eaa259ed18181479e504799f074"
    ),
    "correction/awake-0/cache/2026-08-16 UTC source-daily/15:140a3cc134027b34 canonical": (
        "224229ef51a1f350414af046d7c2a5538803f78395fd0baa1d39f54d9cda11a8"
    ),
    "correction/awake-0/cache/2026-08-17 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 88a53627492a371c6b8c61a4e0f6f03573cc0883dcd9b4375a70dd768d3cfaff"
    ),
    "correction/awake-0/cache/2026-08-17 UTC source-daily/15:140a3cc134027b34 canonical": (
        "ba08fb5d258a080ec8208753ae0b16a7e4de38d53bb46eda8fc646e4bb11b9f7"
    ),
    "correction/awake-0/cache/2026-08-18 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 3ea9476361c67b88ce52efc20ad2e60bafdff92b6f2ff98e2c47a39631e2d0df"
    ),
    "correction/awake-0/cache/2026-08-18 UTC source-daily/15:140a3cc134027b34 canonical": (
        "be16763a14f51739f02220b1bd9c70f60366fd6b8f8483c02848abc2dfcb2734"
    ),
    "correction/awake-0/cache/2026-08-19 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 7f03fa0266bf3c0ce5ef44043f456c7446a98cebeeb9d0ac4b53ae84c3c1fe98"
    ),
    "correction/awake-0/cache/2026-08-19 UTC source-daily/15:140a3cc134027b34 canonical": (
        "e61aea34ccdfd43637c9f2dd83043cc7ec25ce59383c6a55a26fa3854c71848a"
    ),
    "correction/awake-0/cache/2026-08-20 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 0261da77bc2307767d68f10465cb874c44c3a37d48e4ebaeed6f32e3e3483c17"
    ),
    "correction/awake-0/cache/2026-08-20 UTC source-daily/15:140a3cc134027b34 canonical": (
        "0904f0f832e27745dd216b2f61bd8daca68cc29e454cedd0426fe2f535c6eca6"
    ),
    "correction/awake-0/cache/2026-08-21 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 503cde7bdf9b55e84c2c4515c5d8dcbe625cbd1d5664965ffb287ae8cff3f3ac"
    ),
    "correction/awake-0/cache/2026-08-21 UTC source-daily/15:140a3cc134027b34 canonical": (
        "2217af267ca532ee236f1dc167b07dea2d343d1c727af598e3728da45a18485a"
    ),
    "correction/awake-0/cache/2026-08-22 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 563bee97bd9e4a772264695040ee2d671ba6fd2b1d80fee2147b284d1a319517"
    ),
    "correction/awake-0/cache/2026-08-22 UTC source-daily/15:140a3cc134027b34 canonical": (
        "45a0cd9a52ee701a169968e683484dae5119a71d406fd1a7c41b1a442782441b"
    ),
    "correction/awake-0/cache/2026-08-23 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 d4f9050334f630aa0f16d96ac0d689e6490c2bdcb522ee70f95c3efad1a4d65b"
    ),
    "correction/awake-0/cache/2026-08-23 UTC source-daily/15:140a3cc134027b34 canonical": (
        "36c9b434a579438510dc7c7315632a7b6ef19188e95e68135743281a82c1f00d"
    ),
    "correction/awake-0/cache/2026-08-24 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 4a8727237401cdd6554ed0eae9a4a052905146a8cb3647431ed0c115e4f0b1f1"
    ),
    "correction/awake-0/cache/2026-08-24 UTC source-daily/15:140a3cc134027b34 canonical": (
        "9cd63260384b719c10803352bfd39218508000a24330b37cd401ddd366f74d1c"
    ),
    "correction/awake-0/cache/2026-08-25 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 4e43df3b69ea35ed251861aea90e20c3344679f137f296720326fb2734b44f5f"
    ),
    "correction/awake-0/cache/2026-08-25 UTC source-daily/15:140a3cc134027b34 canonical": (
        "7c73913d5aca6b97b1eb34402d43dcfa987b24ee0ccec7d7d9ddc3072de81a3f"
    ),
    "correction/awake-0/cache/2026-08-26 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 e7bb1333ba7be48961d3150c3f0c4caa4b47cfac1f3e3bba7c50e47f7c95f4a1"
    ),
    "correction/awake-0/cache/2026-08-26 UTC source-daily/15:140a3cc134027b34 canonical": (
        "f3932b3ee0a30c44afca925cfa5f2f32c248ee5e8d498e3813bc7a9b0fa77fbf"
    ),
    "correction/awake-0/cache/2026-08-27 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 1fbcf03a7efab1d9039e030a59057e86a37fc8033fc5f87f2fdfdf65f8417926"
    ),
    "correction/awake-0/cache/2026-08-27 UTC source-daily/15:140a3cc134027b34 canonical": (
        "b96ed074cfc0f114e361544b8186f7fe3c7488b371fe1bd719c88a83624eec53"
    ),
    "correction/awake-0/cache/2026-08-28 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 343f85f9af7c0e5f6c1052d2e7b0df88e608fa0b0b41d68b3890a7de26522ad4"
    ),
    "correction/awake-0/cache/2026-08-28 UTC source-daily/15:140a3cc134027b34 canonical": (
        "e189829c9ebed3120e94652c170aa0a85c973fd0b9f94225863962aa85326256"
    ),
    "correction/awake-0/cache/2026-08-29 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 034e5df6a058a06be5aa16bad112b68b20312b916798b28c8347cb31e3d0e5ef"
    ),
    "correction/awake-0/cache/2026-08-29 UTC source-daily/15:140a3cc134027b34 canonical": (
        "bd783604ead2bc8e9c1f0ac66df72dee5a0d9d0b1ef6116331e740d0d63be300"
    ),
    "correction/awake-0/cache/2026-08-30 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 bd38c264d2ab1ac8e4986d94e229d112291aeffe73aa6bbd115f35b184c75f00"
    ),
    "correction/awake-0/cache/2026-08-30 UTC source-daily/15:140a3cc134027b34 canonical": (
        "65e49db469a8cfdd99f89c9372d7461b6b0330b264a98251f42aee2aa2f450c3"
    ),
    "correction/awake-0/cache/2026-08-31 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 4adcd158ef5cf2385a4f32c6323061b3eaf8509f1d36ee91390661f72e4a812d"
    ),
    "correction/awake-0/cache/2026-08-31 UTC source-daily/15:140a3cc134027b34 canonical": (
        "b76d5be2d42a896cfc0db2d731d703a138e4daf48adcf525d71a7163b8ab6b33"
    ),
    "correction/awake-0/cache/2026-09-01 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 e32b629944760fc707abe18594d6f9455cbe7a0d4178a4b847bee8bc6dedbb95"
    ),
    "correction/awake-0/cache/2026-09-01 UTC source-daily/15:140a3cc134027b34 canonical": (
        "fbf657f944f9ab8643fdf9a5dd5b913c5f8507182ac256f423da096e680cd51b"
    ),
    "correction/awake-0/cache/2026-09-02 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 77500e10837ce8a4986d1fc3d6fbad58c4cfccf54764563d55ad131a391aa93d"
    ),
    "correction/awake-0/cache/2026-09-02 UTC source-daily/15:140a3cc134027b34 canonical": (
        "5178c926ad4eee93e1c1c0c7ac78008d4195118e8e0e4d94575e34d502731339"
    ),
    "correction/awake-0/cache/2026-09-03 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 838b9ebe8c2fc93c5ce5d9fa18c170e69be453fbb01b4966480878d419988d02"
    ),
    "correction/awake-0/cache/2026-09-03 UTC source-daily/15:140a3cc134027b34 canonical": (
        "68887e77e24b10d17c5abc2e8191b831b8822ed29995a1ddd2b0265ea9f99587"
    ),
    "correction/awake-0/cache/2026-09-04 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 93c9ec881cf40169a9e4aba81f84c36902b68699441dd3bee15aa4339bc04f88"
    ),
    "correction/awake-0/cache/2026-09-04 UTC source-daily/15:140a3cc134027b34 canonical": (
        "f5d237dd1de2b8fb98569c84c2c81a25831f6b8dc08c96e38ec17a9a6081e851"
    ),
    "correction/awake-0/cache/2026-09-05 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 4f2c96ed6f6cd0a55e7295695ad18d10c2928fe9d68e1fa5c3f2186f5e2ab2ff"
    ),
    "correction/awake-0/cache/2026-09-05 UTC source-daily/15:140a3cc134027b34 canonical": (
        "0d9b2b212086081d715b94426c8c22b7afb3fefb17fbb46961e038c632b5a476"
    ),
    "correction/awake-0/cache/2026-09-06 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 7f1e1dc30fa063047ed8bba2671bac2fbd7c7ba9008c014635196640ac707fd7"
    ),
    "correction/awake-0/cache/2026-09-06 UTC source-daily/15:140a3cc134027b34 canonical": (
        "38f4b27a90839d304dc96ec000d112a4a16a1159e392c9a8dc46409e8436fe4b"
    ),
    "correction/awake-0/cache/2026-09-07 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 5771a1349cc7bc9db429f26eab9e7eb9e1a0628ea1c503dbf8fd370051907257"
    ),
    "correction/awake-0/cache/2026-09-07 UTC source-daily/15:140a3cc134027b34 canonical": (
        "5dbc068ac5bf91eb46856a5e9abd7059dab5071c3fc15e6d8bbf9083f7087a72"
    ),
    "correction/awake-0/cache/2026-09-08 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 344c42bb6b19a80ad9d6ce121f220773095cd2c618a0a5418385f4a3f0089da8"
    ),
    "correction/awake-0/cache/2026-09-08 UTC source-daily/15:140a3cc134027b34 canonical": (
        "3f84a6e21374c9c4621063fdad746b4b6e0a68967c793963d531fb4e9c24183a"
    ),
    "correction/awake-0/cache/2026-09-09 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 74fc005c6a808d1b0d58d88b39a2d17fae51acd7bd2ac26ba7d08e2667b4bda4"
    ),
    "correction/awake-0/cache/2026-09-09 UTC source-daily/15:140a3cc134027b34 canonical": (
        "ff869571ccd9bbb1697c6a9a0157c91f748de121982d1a664da6bc8dc17e6834"
    ),
    "correction/awake-0/cache/2026-09-10 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 7919c6a693b55950f262582661bbbb50cb2f7509a2e971882b11673fd89e90f4"
    ),
    "correction/awake-0/cache/2026-09-10 UTC source-daily/15:140a3cc134027b34 canonical": (
        "6c8bc68b4652674ccd85d1525ff033e7e7269d5b1a0d9770ca0bde664e807475"
    ),
    "correction/awake-0/cache/2026-09-11 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 1a7061133f7775c0ac9faf3597c115832a6579b156b99a2eea1d45dd70d614c7"
    ),
    "correction/awake-0/cache/2026-09-11 UTC source-daily/15:140a3cc134027b34 canonical": (
        "59aca6b19f29fe406e0f3fc3202d9d1de0a6fb1de9a5fba7d6bc748fc65af6ce"
    ),
    "correction/awake-0/cache/2026-09-12 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 3d741e3b8630d59179b965fff7bb2e73d37401f851f5587dd1e9121170077e90"
    ),
    "correction/awake-0/cache/2026-09-12 UTC source-daily/15:140a3cc134027b34 canonical": (
        "a96287ce544f0252ee7dc9a93bd8f57bf2590f4ebe473d2b5f6fb0cf63bf61e5"
    ),
    "correction/awake-0/cache/2026-09-13 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 8795933dd71ea28a2ca61b07a65d187e96da629df3c127593ca6d84225ef0e3e"
    ),
    "correction/awake-0/cache/2026-09-13 UTC source-daily/15:140a3cc134027b34 canonical": (
        "9c08271fe50ccd9d218d43dfc403c675f18f790d9713733aa7c3e4b184e4d0e5"
    ),
    "correction/awake-0/cache/2026-09-14 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 6e6b55ab1583bd839ff679239fd021f129002d611a8cec75a4cd4a85d3a6cf8c"
    ),
    "correction/awake-0/cache/2026-09-14 UTC source-daily/15:140a3cc134027b34 canonical": (
        "922044fce934ae5afbf645c4698c373b921f81a8ef6181ceea0bebfbe2c25eaa"
    ),
    "correction/awake-0/cache/2026-09-15 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 ba8e3f4c937b4b98e0bc26281ff225fcbaebc593c7508feb886a0ccb306a3df0"
    ),
    "correction/awake-0/cache/2026-09-15 UTC source-daily/15:140a3cc134027b34 canonical": (
        "cf99c169c798a12f3c7849d2e28380f4bf395744a89b2fdb0cb58e6971573840"
    ),
    "correction/awake-0/cache/2026-09-16 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 8f8e60f30978c36e4e54731c475ec4fe373d0869bf29052c63287891f35f883e"
    ),
    "correction/awake-0/cache/2026-09-16 UTC source-daily/15:140a3cc134027b34 canonical": (
        "3c0834e072caafce63fbb9c096198b18c77e0ff0025ac91e5ce1d03531aab760"
    ),
    "correction/awake-0/cache/2026-09-17 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 6728695e4c2616ad8fd3eaac6426217877601c608a214341b4e8642995e301cd"
    ),
    "correction/awake-0/cache/2026-09-17 UTC source-daily/15:140a3cc134027b34 canonical": (
        "301ce9e0d9515d3b2000c90e583f68dccf41a8166c86ecd659f8c5b445ba33f9"
    ),
    "correction/awake-0/cache/2026-09-18 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 94e1c3c5d82383171f92df02742fd65aaf2ff7d1785648d80f20ca5b307632f7"
    ),
    "correction/awake-0/cache/2026-09-18 UTC source-daily/15:140a3cc134027b34 canonical": (
        "144e50131fb1ce85bf52db232cff23bac83ac83ef0e99460be490027c5c29627"
    ),
    "correction/awake-0/cache/2026-09-19 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 a5ba738b590d7b261cfac827759e7a768466af7f2113b8f8b8b1521ae892c340"
    ),
    "correction/awake-0/cache/2026-09-19 UTC source-daily/15:140a3cc134027b34 canonical": (
        "44f889afa9ea9f72218a7b0d025de5f21730dafc01970eca510122a9b213831e"
    ),
    "correction/awake-0/cache/2026-09-20 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 002d209d97007095214e8029a9e82b451208bbe4b38e05012b8d46a7715eed5b"
    ),
    "correction/awake-0/cache/2026-09-20 UTC source-daily/15:140a3cc134027b34 canonical": (
        "79e4fc11d85d8111d6a4f9b58d41d968189da45cf01e9aee1e29fdd16ca00c39"
    ),
    "correction/awake-0/cache/2026-09-21 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 279d7f7aae2deaede3353c5ac190e2a70a436d239f98d1388b7c32eda6a43fd5"
    ),
    "correction/awake-0/cache/2026-09-21 UTC source-daily/15:140a3cc134027b34 canonical": (
        "af1b5067e9fed7bb8cb65ebfc5b3f84d93db00aef09843462cf163926c9a1bf6"
    ),
    "correction/awake-0/cache/2026-09-22 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 3567161b270ecc311eb1c7e86a84acbdf774a800a1ef44aa70bc6230e148eae7"
    ),
    "correction/awake-0/cache/2026-09-22 UTC source-daily/15:140a3cc134027b34 canonical": (
        "c9c2341dfe5a1aa56531bee0d5b172f43a9db3f7787567793d7e59366fa13887"
    ),
    "correction/awake-0/cache/2026-09-23 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 ca0f6711c1bb2eca98911f9d288bf0092000051e9473421d2142254e830f42c2"
    ),
    "correction/awake-0/cache/2026-09-23 UTC source-daily/15:140a3cc134027b34 canonical": (
        "ecbb73b68f3bb2a7a44cd0a7ff7c01ebad4012eab8e2f2c42b2865bab7462814"
    ),
    "correction/awake-0/cache/2026-09-24 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 c33c7a70ba5067c1fd6b9ee3c10f9a2381c7a55ef9e6b666d125a934ab90260c"
    ),
    "correction/awake-0/cache/2026-09-24 UTC source-daily/15:140a3cc134027b34 canonical": (
        "44998c9c973c336e1ab3618ca14917e009d8842898bde40439e13984a44cdaa6"
    ),
    "correction/awake-0/cache/2026-09-25 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 6272b7dd6a57fedda463a88241e4037828c96c085c2995deac629269a8eeae22"
    ),
    "correction/awake-0/cache/2026-09-25 UTC source-daily/15:140a3cc134027b34 canonical": (
        "b6abf825460dbad7bc9a6c3f9921b0bfbdb1c78f1e65bbd2aa5916e4f9b8f264"
    ),
    "correction/awake-0/cache/2026-09-26 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 51442300e2de8c58280857fcbea67049c99b70c19b75d7f64960530fc243a116"
    ),
    "correction/awake-0/cache/2026-09-26 UTC source-daily/15:140a3cc134027b34 canonical": (
        "03a2bbe608d55b9b8db3959afcf5102278eeacf76c7bfa843bb978e23fccf9f0"
    ),
    "correction/awake-0/cache/2026-09-27 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 0d723c4742b6299883eb196a8e09345b5c5ed48835767be39b933b6201670a82"
    ),
    "correction/awake-0/cache/2026-09-27 UTC source-daily/15:140a3cc134027b34 canonical": (
        "5500e3a1ff201225863a5538fc53ab95155bc9cecf3d77a40bfb94fae16057fa"
    ),
    "correction/awake-0/cache/2026-09-28 UTC source-daily/15:140a3cc134027b34": (
        "1 1 1 2532 632ab02f41f87b0124f44c46d140d2740dca59d3bd42e85e8c4806481d232872"
    ),
    "correction/awake-0/cache/2026-09-28 UTC source-daily/15:140a3cc134027b34 canonical": (
        "2c5f8f2d0e6228f9974cc98bfa7dd349c134b056466859394aaeb16c595442a0"
    ),
    "correction/awake-0/cache/2026-09-29 UTC source-daily/14": (
        "2 2 2 34209 2611c7a20681a5c5e5d674a5f7c05e72e3bf07be00fff8e1ae49ce709b1d934d"
    ),
    "correction/awake-0/cache/2026-09-29 UTC source-daily/14 canonical": (
        "a8fc2c8392ef8dcab675b56f724a9d7c285b7e37e6c6ed361c68c1a1f5f6a29b"
    ),
    "correction/awake-0/cache/2026-09-29 UTC source-daily/15:140a3cc134027b34": (
        "2 2 2 100588 9afe129355caa2efb92c8c3d74c87494b2d4bbc8de10c40ea66509b257fdbe1e"
    ),
    "correction/awake-0/cache/2026-09-29 UTC source-daily/15:140a3cc134027b34 canonical": (
        "129ab0da9120028f18262845f465cd77225b74b0e9156cb47b004581032ed7df"
    ),
    "correction/awake-0/package/True/checks/daily.jsonl": (
        "1da57a69337c7507a85f6e86fc511885ea2a40467f8f0eef8b2a3cd3d5c6e4e1"
    ),
    "correction/awake-0/package/False/checks/daily.jsonl": (
        "1da57a69337c7507a85f6e86fc511885ea2a40467f8f0eef8b2a3cd3d5c6e4e1"
    ),
    "correction/awake-0/baseline": (
        "52842c16e5958291bc0bcd662526d13b61513669ccd3aa20898fdf31ef0096b6"
    ),
    "correction/awake-0/baseline-streams": (
        "8f7cb7e338c4c49ece6439a27439a28e5d6fc4c29216eff8f98171ba4580146a"
    ),
    "correction/awake-0/baseline-selected": (
        "4d406998ac703b1ca3f403607e3a6e7e645b48174ae06998998d803bddcaf168"
    ),
    "correction/awake-0/baseline-selected-steps": (
        "40b8d50a0e18464df36ee876328081e629671b3e5b7efd2a162ce80f8fd3f4eb"
    ),
    "correction/awake-0/analyze": (
        "a630b51791af6805ed77a94e712a0b10a22e80fd8884d9b99c422378408d5627"
    ),
    "correction/awake-0/relationship": (
        "423b3f477c846e90e3b22ce08f9bfb13498335ddb9faaec23d1826b098add1d2"
    ),
    "correction/awake-0/sleep": "98bfe30dd6ce6f2c32dea5df9041c7afb54d02abd155ef2121ffe3907d3e8783",
    "correction/awake-0/sleep-selected": (
        "927550911a99819a8b7fa54adee561520f39d99539c0d4381e9e1da64ae27cb1"
    ),
    "correction/awake-0/daily": "53cd418ce5b74d66611b6901d327dede7a3a997da09051628ecad79884ec3aa4",
    # The parent's own full daily digests (before the count normalization): the
    # current reply with only the parent's summary counts restored must reproduce them.
    "correction/awake-3601/daily-full": (
        "907114686b2dcad99ff52af9481aa4ee2fd0ef19e660064dbadfc04975647180"
    ),
    "correction/awake-0/daily-full": (
        "14ee5848d3c7c6a22d7fc02af5c362c1642daa6737c631b6be9356ecafc71aae"
    ),
    "correction/awake-0/baseline-streams-paged/0": (
        "8f7cb7e338c4c49ece6439a27439a28e5d6fc4c29216eff8f98171ba4580146a"
    ),
    "correction/awake-0/dashboard/board": (
        "200 cdb902b30e3af02ac09295df0929953ad137d7c08d1aa377ef30dd98b3f34553"
    ),
    "correction/awake-0/dashboard/baseline": (
        "200 ad380b70deeb863eef10f3547c4467d940ca14fa2ab6c88105ce8d1e7ab44a89"
    ),
    "correction/awake-0/dashboard/baseline-displayed": (
        "200 ad380b70deeb863eef10f3547c4467d940ca14fa2ab6c88105ce8d1e7ab44a89"
    ),
    "correction/awake-0/dashboard/baseline-displayed/rows": '{"sleep_seconds":0}',
}

# Approved differences against the parent, each attributed field by field (S6.06), equal on
# both engines: S1.11 takes a selected row's reasons from its selected links only (their
# own fold and the step adapter's facts), never from the scientific union of its stream.
# Each entry: fact -> (parent value above, current value, attribution).
AUTHORIZED_DELTAS = {
    "neighbor/only/baseline-selected": (
        "39094eba5dc8457b08f22b09025930b25b1f1aa6a78ca97cd79168db502d423d",
        "45d7886a5a298c138bb24faf77ba43ffd1bbbce36f672429dfb57de742e6b227",
        "steps row reason_codes lose missing_observations and no_value: they came from the "
        "rejected -5 neighbor, which is no selected link; value 20 and evidence unchanged",
    ),
    "neighbor/only/baseline-selected-steps": (
        "ce05c6a0ca7b97576298244d1388cc49373a70df8ebfa735f061baa601337a4a",
        "7528ebecca42ae70544a7668f091817888a6b21193b32c5081721bb454a3f78c",
        "the same steps row: reason_codes lose missing_observations and no_value",
    ),
    "correction/awake-0/baseline-selected": (
        "4d406998ac703b1ca3f403607e3a6e7e645b48174ae06998998d803bddcaf168",
        "e9681bfc8a0d026e993f6f6cc8f26eaf54d8297fd1fafff3d56c98146523bb71",
        "sleep_seconds row reason_codes lose overlap_estimated: the selected sessions' own "
        "fold has no overlap of a fraction below one; value and evidence unchanged",
    ),
    "correction/awake-3601/baseline-selected": (
        "bd547937836a07f8bf3cea69b50ab9a65ce9238264a4efeaa20b1f3ba9d26b9a",
        "2ba4691b4cd99adbdc39878ec8249e6ccb158953140bec612904d9dd7b0f4adb",
        "sleep_seconds row reason_codes lose numeric_overflow:sleep_estimate and "
        "overlap_estimated: both came from the corrected session, which is no selected link; "
        "value and evidence unchanged",
    ),
}
