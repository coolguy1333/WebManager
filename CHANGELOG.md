# Changelog

## [2.24.1](https://github.com/coolguy1333/WebManager/compare/v2.24.0...v2.24.1) (2026-12-29)


### Bug Fixes

* ignore X-Forwarded-Host and allow-list site config directives ([76fdac1](https://github.com/coolguy1333/WebManager/commit/76fdac18a7d5bf76335de58f260bd0d1737304b5))
* ignore X-Forwarded-Host and allow-list site config directives ([9c77437](https://github.com/coolguy1333/WebManager/commit/9c7743774864672a14c6adcb7a32d8bb46d33787))

## [2.24.0](https://github.com/coolguy1333/WebManager/compare/v2.23.0...v2.24.0) (2026-12-22)


### Features

* **apps:** limit build memory and CPU, warn about sites next to the dashboard ([da85294](https://github.com/coolguy1333/WebManager/commit/da85294ba3466d0290743c4b4b771e3ded61b991))
* **apps:** limit the memory and CPU that app image builds may use ([b0f6c51](https://github.com/coolguy1333/WebManager/commit/b0f6c518fe701cc607f29acce696740f5352fd25))
* **system:** warn when sites are hosted next to the dashboard's address ([c3b2108](https://github.com/coolguy1333/WebManager/commit/c3b2108d6fef87311336d99f240c90b80b5c6718))

## [2.23.0](https://github.com/coolguy1333/WebManager/compare/v2.22.1...v2.23.0) (2026-12-22)


### Features

* changing or resetting a password signs the account out on other devices ([5b0442c](https://github.com/coolguy1333/WebManager/commit/5b0442c15c09a1430eef8aefed00e91ca2e47a3e))
* end other sign-ins on a password change, and sign out everywhere ([5131e0d](https://github.com/coolguy1333/WebManager/commit/5131e0d2e4da94bd75cecb09179a832ac945a350))
* end other sign-ins on a password change, and sign out everywhere ([5b0442c](https://github.com/coolguy1333/WebManager/commit/5b0442c15c09a1430eef8aefed00e91ca2e47a3e))


### Bug Fixes

* an app's Dockerfile can't ADD from this server or a private network address ([2eb223b](https://github.com/coolguy1333/WebManager/commit/2eb223b9861fc343dc23a582a45b168e48667bf8))
* delete areas look the same for sites, apps and the admin pages ([2eb223b](https://github.com/coolguy1333/WebManager/commit/2eb223b9861fc343dc23a582a45b168e48667bf8))
* every button on the sign-in pages has the same height ([2eb223b](https://github.com/coolguy1333/WebManager/commit/2eb223b9861fc343dc23a582a45b168e48667bf8))
* refuse app builds that download from private addresses, and tidy four layouts ([bd30770](https://github.com/coolguy1333/WebManager/commit/bd307700c93ae3c58544e986eb9bf78e7965bc01))
* refuse app builds that download from private addresses, and tidy four layouts ([2eb223b](https://github.com/coolguy1333/WebManager/commit/2eb223b9861fc343dc23a582a45b168e48667bf8))
* the folder picker's options use the same boxes as a site's settings ([2eb223b](https://github.com/coolguy1333/WebManager/commit/2eb223b9861fc343dc23a582a45b168e48667bf8))
* the People & access tabs no longer shift on the Plans page ([2eb223b](https://github.com/coolguy1333/WebManager/commit/2eb223b9861fc343dc23a582a45b168e48667bf8))

## [2.22.1](https://github.com/coolguy1333/WebManager/compare/v2.22.0...v2.22.1) (2026-12-21)


### Bug Fixes

* a failed start no longer leaves an app busy ([508e03f](https://github.com/coolguy1333/WebManager/commit/508e03fe2515c9294265e72210065dc8a75bafeb))
* a long site name no longer squeezes into a narrow column ([77a553c](https://github.com/coolguy1333/WebManager/commit/77a553cd691e081b054ac322e4901f3ff5413dfe))
* a replica no longer runs out of open files while its primary is down ([508e03f](https://github.com/coolguy1333/WebManager/commit/508e03fe2515c9294265e72210065dc8a75bafeb))
* a sync still running at promotion can't overwrite the new primary's data ([508e03f](https://github.com/coolguy1333/WebManager/commit/508e03fe2515c9294265e72210065dc8a75bafeb))
* additional-domain rows show the whole address type and address ([77a553c](https://github.com/coolguy1333/WebManager/commit/77a553cd691e081b054ac322e4901f3ff5413dfe))
* an app folder that links outside its repository is not built ([508e03f](https://github.com/coolguy1333/WebManager/commit/508e03fe2515c9294265e72210065dc8a75bafeb))
* an unconfirmed sign-up password stops working once the address is proven another way ([508e03f](https://github.com/coolguy1333/WebManager/commit/508e03fe2515c9294265e72210065dc8a75bafeb))
* answers relayed from the primary carry one Content-Type ([508e03f](https://github.com/coolguy1333/WebManager/commit/508e03fe2515c9294265e72210065dc8a75bafeb))
* bugs, security holes and layout problems from the December review ([99a8d39](https://github.com/coolguy1333/WebManager/commit/99a8d39e888fc5d6a49f37797fb80b900d567c59))
* changing an existing share works on a site at its sharing limit ([508e03f](https://github.com/coolguy1333/WebManager/commit/508e03fe2515c9294265e72210065dc8a75bafeb))
* close review findings in replication, the config checker and sign-in ([508e03f](https://github.com/coolguy1333/WebManager/commit/508e03fe2515c9294265e72210065dc8a75bafeb))
* connector reads on a replica no longer re-fetch the database ([508e03f](https://github.com/coolguy1333/WebManager/commit/508e03fe2515c9294265e72210065dc8a75bafeb))
* each reason a site needs attention is on its own line ([77a553c](https://github.com/coolguy1333/WebManager/commit/77a553cd691e081b054ac322e4901f3ff5413dfe))
* repository hosts with a trailing dot or non-ASCII letters are refused ([508e03f](https://github.com/coolguy1333/WebManager/commit/508e03fe2515c9294265e72210065dc8a75bafeb))
* root helper scripts never write through links or paste settings into code ([508e03f](https://github.com/coolguy1333/WebManager/commit/508e03fe2515c9294265e72210065dc8a75bafeb))
* smaller spacing slips in save bars, docs, analytics and team buttons ([77a553c](https://github.com/coolguy1333/WebManager/commit/77a553cd691e081b054ac322e4901f3ff5413dfe))
* the Cloudflare worker survives a failed round ([508e03f](https://github.com/coolguy1333/WebManager/commit/508e03fe2515c9294265e72210065dc8a75bafeb))
* the Connect Claude card is centred with its text and buttons lined up ([77a553c](https://github.com/coolguy1333/WebManager/commit/77a553cd691e081b054ac322e4901f3ff5413dfe))
* the connector's update_site keeps a site with no public domain internal ([508e03f](https://github.com/coolguy1333/WebManager/commit/508e03fe2515c9294265e72210065dc8a75bafeb))
* the dashboard's sign-in limits count each visitor, not the tunnel ([508e03f](https://github.com/coolguy1333/WebManager/commit/508e03fe2515c9294265e72210065dc8a75bafeb))
* the Nginx config check reads words exactly as Nginx does ([508e03f](https://github.com/coolguy1333/WebManager/commit/508e03fe2515c9294265e72210065dc8a75bafeb))
* the Servers and Apps tables stack until there is room beside the sidebar ([77a553c](https://github.com/coolguy1333/WebManager/commit/77a553cd691e081b054ac322e4901f3ff5413dfe))
* tidy layouts the page review found broken or cramped ([77a553c](https://github.com/coolguy1333/WebManager/commit/77a553cd691e081b054ac322e4901f3ff5413dfe))

## [2.22.0](https://github.com/coolguy1333/WebManager/compare/v2.21.0...v2.22.0) (2026-12-20)


### Features

* add a What to do line to alerts that lacked one ([637653b](https://github.com/coolguy1333/WebManager/commit/637653b046e55f5475c581314029aa3151ce05b9))
* add a What to do line to alerts that lacked one ([76df8be](https://github.com/coolguy1333/WebManager/commit/76df8be21a4457d84e53cf8508a2d2e5056837b4))

## [2.21.0](https://github.com/coolguy1333/WebManager/compare/v2.20.1...v2.21.0) (2026-12-20)


### Features

* clear leftover disk space automatically ([30ea8b2](https://github.com/coolguy1333/WebManager/commit/30ea8b2cedda0fcdfa6694cba46c64e659cd32bb))
* clear leftover disk space automatically ([f895adb](https://github.com/coolguy1333/WebManager/commit/f895adb0273c88df327ce40ce0a1e42e2b8b7506))

## [2.20.1](https://github.com/coolguy1333/WebManager/compare/v2.20.0...v2.20.1) (2026-12-19)


### Bug Fixes

* keep managed nginx configs owned by the webmanager user ([e788c5c](https://github.com/coolguy1333/WebManager/commit/e788c5c43579b7f52cce7baba1fc4c1f04596417))
* keep managed nginx configs owned by the webmanager user ([108130d](https://github.com/coolguy1333/WebManager/commit/108130d0fde00bc5b109d5da9d37bb953a3b655c))

## [2.20.0](https://github.com/coolguy1333/WebManager/compare/v2.19.0...v2.20.0) (2026-12-19)


### Features

* change a source's address in place when its repository moves ([7fd17cd](https://github.com/coolguy1333/WebManager/commit/7fd17cdb06acbce2b712d47dea3b8499118e1ec7))
* change a source's address in place when its repository moves ([1476e41](https://github.com/coolguy1333/WebManager/commit/1476e41fbb19719984d54cf2f01f19019f417c24))


### Bug Fixes

* explain git host resets and server errors in plain words ([9092011](https://github.com/coolguy1333/WebManager/commit/9092011f68f7bc2898efb34a2dbc62fec9c6d903))
* keep the replica data snapshot going while a source is cloned ([fb55bbf](https://github.com/coolguy1333/WebManager/commit/fb55bbf261e46e1e183798bae9b3cd68bd2d1742))

## [2.19.0](https://github.com/coolguy1333/WebManager/compare/v2.18.0...v2.19.0) (2026-12-17)


### Features

* let the Claude connector make changes, not only read ([7c7484e](https://github.com/coolguy1333/WebManager/commit/7c7484ef10dc8fd488e184240b5d5a5051916eb3))
* let the Claude connector make changes, not only read ([0625ae5](https://github.com/coolguy1333/WebManager/commit/0625ae5cd19ebd0dbdfe2b87638e2b6a030f087a))

## [2.18.0](https://github.com/coolguy1333/WebManager/compare/v2.17.5...v2.18.0) (2026-12-17)


### Features

* add a read-only Claude connector (MCP) at /mcp ([a6810ee](https://github.com/coolguy1333/WebManager/commit/a6810ee9d8a6d6597a3b6c6c63767b3b3bf50e94))
* add a read-only Claude connector (MCP) at /mcp ([85cd853](https://github.com/coolguy1333/WebManager/commit/85cd8531ff1018bfd89e8bd471efa39864dac560))

## [2.17.5](https://github.com/coolguy1333/WebManager/compare/v2.17.4...v2.17.5) (2026-12-15)


### Bug Fixes

* remove owner-specific setup details ([f3b4d92](https://github.com/coolguy1333/WebManager/commit/f3b4d9292dee8b248803599fdb85570aec3bfb68))
* remove owner-specific setup details ([8848c36](https://github.com/coolguy1333/WebManager/commit/8848c3612da6a755483e8e13151d1f72e1deac3b))

## [2.17.4](https://github.com/coolguy1333/WebManager/compare/v2.17.3...v2.17.4) (2026-12-14)


### Bug Fixes

* replace personal email with routing address ([08dbffd](https://github.com/coolguy1333/WebManager/commit/08dbffd06d78c41c117ed775f10d9d12318ec8ba))
* replace personal email with routing address ([594fda9](https://github.com/coolguy1333/WebManager/commit/594fda928a1d6aa20fcda4ee650ddacfc21658fe))
* use generic example LAN addresses in hints ([d6c8901](https://github.com/coolguy1333/WebManager/commit/d6c890129e1f57d78b23ad7ed0bbe53f72295275))

## [2.17.3](https://github.com/coolguy1333/WebManager/compare/v2.17.2...v2.17.3) (2026-12-14)


### Bug Fixes

* let servers install updates again by skipping demo runs there ([63b747b](https://github.com/coolguy1333/WebManager/commit/63b747b05f91768887a836ad72043a7b6fca2d5b))
* let servers install updates again by skipping demo runs there ([9cb22db](https://github.com/coolguy1333/WebManager/commit/9cb22db393083759d918937e7874f3ea52d22f6a))

## [2.17.2](https://github.com/coolguy1333/WebManager/compare/v2.17.1...v2.17.2) (2026-12-14)


### Bug Fixes

* keep what was typed when adding a domain or deploying is refused ([fb80e84](https://github.com/coolguy1333/WebManager/commit/fb80e84685d66c43220e4c3ec3b687078585808b))
* keep what was typed when adding a domain or deploying is refused ([0cd4416](https://github.com/coolguy1333/WebManager/commit/0cd4416cd3a4e17081e4f688926092f6db483191))
* line up headers, tables and phone layouts that still slipped ([a507ec9](https://github.com/coolguy1333/WebManager/commit/a507ec97a84ecf7f62ce43a9421dc6d7733cb3ef))
* line up headers, tables and phone layouts that still slipped ([4e97e5b](https://github.com/coolguy1333/WebManager/commit/4e97e5b598bfded0e664ef836ac1f8d46cef1db5))

## [2.17.1](https://github.com/coolguy1333/WebManager/compare/v2.17.0...v2.17.1) (2026-12-13)


### Bug Fixes

* one spacing scale, and pages that fit, wrap and read properly on phones ([b8b7065](https://github.com/coolguy1333/WebManager/commit/b8b70652679ece4b5ef3acb7fc5bb27e2e115a4b))
* one spacing scale, and pages that fit, wrap and read properly on phones ([a14e4cf](https://github.com/coolguy1333/WebManager/commit/a14e4cfadcbe5b2884c39bc0481e00e7b00297db))
* stop a symlinked index page reading files outside a site ([693b456](https://github.com/coolguy1333/WebManager/commit/693b456d6554424879f518b6fd213b079eb55612))
* stop a symlinked index page reading files outside a site ([0eb9270](https://github.com/coolguy1333/WebManager/commit/0eb927022d9aadddc5b2e0b706f573bd3d9326ab))
* stop Enter and Reset on settings forms throwing away what was typed ([9dcfb50](https://github.com/coolguy1333/WebManager/commit/9dcfb508b54418a01903b2bf96c26ca0102ace96))
* stop Enter and Reset on settings forms throwing away what was typed ([6f8faba](https://github.com/coolguy1333/WebManager/commit/6f8fabae4abd3fe9118902cd95e1ce01f18f9665))

## [2.17.0](https://github.com/coolguy1333/WebManager/compare/v2.16.4...v2.17.0) (2026-12-10)


### Features

* make system settings easier to scan ([2ce6c20](https://github.com/coolguy1333/WebManager/commit/2ce6c20f9b6901fa6a214845886946cb588f7dd9))
* make the admin pages and settings easier to use ([b644d2f](https://github.com/coolguy1333/WebManager/commit/b644d2f7d5fc021f86f6822ee93ed3dc0b328296))
* tidy the people, access, domains, apps and logs pages ([ce30349](https://github.com/coolguy1333/WebManager/commit/ce303490891ddce9bbec7795c557c112c5cc3f9d))


### Bug Fixes

* tidy loose ends left by the admin redesign ([729bccf](https://github.com/coolguy1333/WebManager/commit/729bccf024bba45e16266058c6bbe33d004e0c45))

## [2.16.4](https://github.com/coolguy1333/WebManager/compare/v2.16.3...v2.16.4) (2026-12-05)


### Bug Fixes

* harden Git source checks and root helper request reads ([b708c34](https://github.com/coolguy1333/WebManager/commit/b708c34f66d6480f5a59f6bdd2dde54528c65f56))
* pin non-admin Git sources to checked public addresses ([477d57b](https://github.com/coolguy1333/WebManager/commit/477d57b472db96f45d086ccef7e91503dcc43e92))
* read root helper request files without following links ([ead033c](https://github.com/coolguy1333/WebManager/commit/ead033cd2a0f66b410cffedf8cbba8c60ac9e300))

## [2.16.3](https://github.com/coolguy1333/WebManager/compare/v2.16.2...v2.16.3) (2026-11-30)


### Bug Fixes

* let the update check's tests pass on any server ([81c445d](https://github.com/coolguy1333/WebManager/commit/81c445d9685003e373dc85977c87281716e3c48e))

## [2.16.2](https://github.com/coolguy1333/WebManager/compare/v2.16.1...v2.16.2) (2026-11-29)


### Bug Fixes

* keep Feedback and Docs in the footer only and link the version to GitHub ([72ca3a0](https://github.com/coolguy1333/WebManager/commit/72ca3a023874b3b8f67f292a2e8c2250dd7f9825))
* leave Cloudflare routes that send an address elsewhere as they are ([6acc3b3](https://github.com/coolguy1333/WebManager/commit/6acc3b37f109e9a31ae8a4f00da880c14773f9e7))

## [2.16.1](https://github.com/coolguy1333/WebManager/compare/v2.16.0...v2.16.1) (2026-11-29)


### Bug Fixes

* let new addresses get Cloudflare routes while existing ones are held ([d7978eb](https://github.com/coolguy1333/WebManager/commit/d7978ebc9c183ad55ee5c8cb5f22bfbc2ca74792))
* release replica names that outlive their server ([70c23b9](https://github.com/coolguy1333/WebManager/commit/70c23b98c658b08a76f60887053eb4f543ed1599))

## [2.16.0](https://github.com/coolguy1333/WebManager/compare/v2.15.0...v2.16.0) (2026-11-29)


### Features

* add a footer with feedback, docs, version, contact and license ([2b4ef61](https://github.com/coolguy1333/WebManager/commit/2b4ef613aab2566f51faa78c0e623a5286b6a2f4))


### Bug Fixes

* let people sign out on phones ([faa7b54](https://github.com/coolguy1333/WebManager/commit/faa7b541eb8b96fab44cb867f4adff2b43304fea))

## [2.15.0](https://github.com/coolguy1333/WebManager/compare/v2.14.0...v2.15.0) (2026-11-29)


### Features

* route every address without wildcards ([9bddeca](https://github.com/coolguy1333/WebManager/commit/9bddeca055574ac52b227cbf83129121c9e33f23))


### Bug Fixes

* make every emailed sign-in link single-use ([df269a8](https://github.com/coolguy1333/WebManager/commit/df269a8200de749b09e0246b8e8eda4fb60cb732))

## [2.14.0](https://github.com/coolguy1333/WebManager/compare/v2.13.0...v2.14.0) (2026-11-29)


### Features

* add a built-in mail server ([fd28d45](https://github.com/coolguy1333/WebManager/commit/fd28d45129f4e56db8cdd78a63421bc2e64579bb))
* add a feedback form with email copies, replies and status emails ([3b61658](https://github.com/coolguy1333/WebManager/commit/3b61658c965556200cead2176ae96d7fe4381068))

## [2.13.0](https://github.com/coolguy1333/WebManager/compare/v2.12.0...v2.13.0) (2026-11-29)


### Features

* email sign-in links and alerts by email or webhook ([f53cb7d](https://github.com/coolguy1333/WebManager/commit/f53cb7d0f97827a8e9a20c318c460c54a87d7548))

## [2.12.0](https://github.com/coolguy1333/WebManager/compare/v2.11.2...v2.12.0) (2026-11-29)


### Features

* let Cloudflare routing manage itself ([6527493](https://github.com/coolguy1333/WebManager/commit/65274938c741eefe73f4b50c1884cdfad179474c))


### Bug Fixes

* verify own domains at their own nameservers and show what the DNS said ([c4294e0](https://github.com/coolguy1333/WebManager/commit/c4294e046e3c074cbe7657e1441b4ed78860cfdb))

## [2.11.2](https://github.com/coolguy1333/WebManager/compare/v2.11.1...v2.11.2) (2026-11-29)


### Bug Fixes

* leave merge commits out of the update notification's change list ([6c28aa0](https://github.com/coolguy1333/WebManager/commit/6c28aa040c09872f71c1241c6e904076cdc07437))
* use merge commits instead of squash merging ([605b1e8](https://github.com/coolguy1333/WebManager/commit/605b1e8dcae7cc28a73a919a676c1388af2a4068))

## [2.11.1](https://github.com/coolguy1333/WebManager/compare/v2.11.0...v2.11.1) (2026-11-29)


### Bug Fixes

* pin people's webhook connections and harden Cloudflare answers ([#56](https://github.com/coolguy1333/WebManager/issues/56)) ([a770156](https://github.com/coolguy1333/WebManager/commit/a77015621dfcaa113b6b79fd571155b971bcaa8c))

## [2.11.0](https://github.com/coolguy1333/WebManager/compare/v2.10.0...v2.11.0) (2026-11-29)


### Features

* route domains through Cloudflare automatically ([#54](https://github.com/coolguy1333/WebManager/issues/54)) ([ab6adf2](https://github.com/coolguy1333/WebManager/commit/ab6adf282b22247fb8290599b64f7793a4a30d21))

## [2.10.0](https://github.com/coolguy1333/WebManager/compare/v2.9.1...v2.10.0) (2026-11-29)


### Features

* choose who can use each shared domain ([#52](https://github.com/coolguy1333/WebManager/issues/52)) ([250218a](https://github.com/coolguy1333/WebManager/commit/250218a7c0d1e346bcb3ac210e6cb445f1d86963))

## [2.9.1](https://github.com/coolguy1333/WebManager/compare/v2.9.0...v2.9.1) (2026-11-29)


### Bug Fixes

* show administrators' teams on the Teams page ([#50](https://github.com/coolguy1333/WebManager/issues/50)) ([bc4af39](https://github.com/coolguy1333/WebManager/commit/bc4af3950ebef45b5fa6257b4dd652b1ed1b2d24))

## [2.9.0](https://github.com/coolguy1333/WebManager/compare/v2.8.0...v2.9.0) (2026-11-29)


### Features

* welcome and getting-started guide ([#48](https://github.com/coolguy1333/WebManager/issues/48)) ([3bc732c](https://github.com/coolguy1333/WebManager/commit/3bc732c6d9720f05ca56aa5b652c5ae244f759a2))

## [2.8.0](https://github.com/coolguy1333/WebManager/compare/v2.7.0...v2.8.0) (2026-11-29)


### Features

* per-account webhooks ([#46](https://github.com/coolguy1333/WebManager/issues/46)) ([c10f61b](https://github.com/coolguy1333/WebManager/commit/c10f61b3a3e0a8a3a2656803d598c1e1e314460d))

## [2.7.0](https://github.com/coolguy1333/WebManager/compare/v2.6.0...v2.7.0) (2026-11-29)


### Features

* notifications carry the details ([#44](https://github.com/coolguy1333/WebManager/issues/44)) ([9058bbe](https://github.com/coolguy1333/WebManager/commit/9058bbe68b556068a89d7a4c1330358202b3d9ab))

## [2.6.0](https://github.com/coolguy1333/WebManager/compare/v2.5.0...v2.6.0) (2026-11-28)


### Features

* read-only status feed for monitors ([#42](https://github.com/coolguy1333/WebManager/issues/42)) ([86e8b9b](https://github.com/coolguy1333/WebManager/commit/86e8b9b44a34b0d87c6f92363c43945d47475825))

## [2.5.0](https://github.com/coolguy1333/WebManager/compare/v2.4.2...v2.5.0) (2026-11-28)


### Features

* read-only GitHub access through a GitHub App ([#40](https://github.com/coolguy1333/WebManager/issues/40)) ([00a2c8b](https://github.com/coolguy1333/WebManager/commit/00a2c8b7767d36543e359f48ba5d5d48c2dfeb5b))

## [2.4.2](https://github.com/coolguy1333/WebManager/compare/v2.4.1...v2.4.2) (2026-11-28)


### Bug Fixes

* security fixes for deploy keys, own domains, setup, analytics and replicas ([#38](https://github.com/coolguy1333/WebManager/issues/38)) ([311e9ce](https://github.com/coolguy1333/WebManager/commit/311e9cef9c13f1d5176c36332cfc3ebc7c537d1a))

## 2.4.1

### Fixes

- **GitHub said "The redirect_uri is not associated with this application".**
  Sign-in with GitHub now uses exactly the registered `/github/callback`
  (not a sub-path, which GitHub Apps refuse), and the callback address picks
  https behind a TLS proxy. If the dashboard's address still differs from what
  GitHub has, a super admin can paste the exact callback URL under
  System > Settings > GitHub.

## 2.4.0

### New

- **Sign up with an email and password, or with GitHub.** Besides Google,
  people can create an account with their email and a password (confirmed
  through an emailed link before they can sign in; forgotten passwords are
  reset by email) or with their GitHub account (GitHub-verified addresses
  only; an existing account with the same address is linked).
- Off until a super admin turns them on under **System > Settings >
  Sign-in and sign-up**. **Anyone may sign up** is off by default, so only
  addresses and domains on the allowed lists can create accounts. New accounts
  start on the default plan and are never administrators.
- **Email** settings (SMTP server, security, login, From address, with a test
  button) for confirmation and reset emails; stored in the database with the
  password encrypted, so replicas get them.
- The **Create an account** page also offers **Sign up with Google**, and
  "Anyone may sign up" applies to Google too.
- Password accounts can change their password on **Your account**.

## 2.3.0

### New

- **Teams and sharing for everyone.** People who aren't administrators can
  make personal teams (**Teams** in the sidebar), add people by email, and
  share their own sites and apps with a person or a team from the site's
  **Sharing** card, as **Can view** or **Can manage**. Sites shared with you
  show in your Sites list and under Teams → Shared with you.
- Personal teams never carry permissions. "Can manage" from a share runs and
  changes a site but can't delete it, change its source or share it on; the
  administrators' site and pool access work as before.

## 2.2.1

### Fixes

- **Docs follow each reader's plan.** The limits table says which plan (or
  that an administrator set custom limits), and an app's default memory and
  CPU shown in the docs never exceed the reader's own per-app cap. Super admins
  see "Yours" instead of a misleading "Applies to others".
- **Own domains.** The pages no longer say super admins can use your domains;
  they're described as private to your account. Verification accepts a value
  pasted with quotes, and explains when the DNS provider added the domain to
  the record name twice.
- Checked end to end with real Nginx: a verified own domain serves its site as
  a subdomain and as the bare domain, other people can't use it, and removing
  it moves the site to the shared domain. The TXT check was tested against a
  real DNS server.

## 2.2.0

### New

- **Connect GitHub.** People can link their GitHub account and deploy any
  repository they can read on GitHub, private ones included, with no deploy
  keys: **Connect GitHub** on Your account, Sources or New site, then pick from
  **Your GitHub repositories** (searchable, private ones marked) or paste the
  https address. A super admin sets it up once under **System > Settings >
  GitHub** with a GitHub OAuth App (the callback URL to register is shown).
  The token is stored encrypted, sent only to github.com (as a Git header
  scoped to `https://github.com/`, never on a command line), used for the
  person's own github.com sources including scheduled updates, and revoked on
  **Disconnect**. Replicas get the setup and connections with the database.

### Fixes

- **Test connection** on Sources reported every real repository as empty
  (2.1.0). It now lists the default branch and branches correctly.
- New site accepts an address without `https://` (like `github.com/you/site`),
  as Sources already did.

## 2.1.0

Upgrading from 2.0.0 needs nothing extra: database changes are migrations, and
existing plans get today's server-wide app limits, so nothing changes until a
super admin edits them.

### Fixes

- **Analytics memory.** The traffic index only keeps hostnames that belong to
  a site (refreshed every cycle), so a flood of made-up subdomains through a
  wildcard tunnel no longer grows memory (50,000 such requests used about
  70 MB; now nothing is kept). A visitor is counted only when the first
  `X-Forwarded-For` value is a real IP address, each day's visitor set is
  capped at 5,000, paths are cut to 200 characters, and logs are read in
  8 MB chunks.
- **Display names.** The activity log shows the account's email (or
  username) next to the display name, so nobody can pass for someone else.
  "WebManager" (any case or spacing) is refused as a name.

### New

- **RAM and CPU limits in plans.** Each plan has "most memory per app (MB)" and
  "most CPUs per app"; blank follows the server's
  `WEBMANAGER_APP_MAX_MEMORY_MB` / `WEBMANAGER_APP_MAX_CPUS`, and nothing goes
  above what the machine has. Apps already over a new cap keep running; their
  Resources page says so and won't save a higher value.
- **Per-person limits.** Custom limits on the People page also cover memory and
  CPUs per app and own domains (blank = the plan's; super admins only). Your
  account shows each person's effective limits.
- **Easier Sources page.** Paste any repository or web page address (HTTPS,
  SSH, `github.com/you/site`, `…/tree/branch`); **Test connection** explains
  failures in plain words; the server's deploy key is shown with a Copy button
  and steps for GitHub, GitLab and Gitea/Forgejo (super admins can make one);
  each source shows its branch, last pull, status and the sites and apps that
  use it, with **Pull now** and a **Remove** that names what depends on it.
- **Docs.** A full guide for building sites and apps to host here, written from
  the code: how folders are found and served, every `webmanager.json` field,
  variables and secrets, `/data`, logs, limits, updates and webhooks, domains,
  troubleshooting, and complete website, Node and Python examples
  (in `webmanager/doc_examples`) tested in WebManager's container settings.
  Contents with anchors; admin topics only for super admins.
- **Everything syncs to replicas.** Besides the database and site/app data, a
  replica now copies the shared dashboard settings, the Google sign-in client
  and the SSH deploy key (with `known_hosts`) every minute, over the
  token-protected peer channel, checked again and written with the same
  permissions. Per-server values (address, role, peer token, cookies/proxy,
  paths, machine-sized limits) stay separate; `WEBMANAGER_DASHBOARD_SETTINGS=0`
  is still respected. **System > Servers > Sync status** shows what synced,
  when, and any errors.
- **Own domains per account.** People whose plan allows it add domains on Your
  account, prove them with a DNS TXT record, and only they and super admins
  can see or use them. Taken, blocked, dashboard and shared-domain overlaps are
  refused. Removing a domain or deleting the account moves its sites to the
  default shared domain (or stops them), with a warning first. Plans get "can
  add own domains" and "most own domains" (Advanced: 3 on new installs).
