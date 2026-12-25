# Двухфакторная аутентификация (2FA)

В DataLens добавлена двухфакторная аутентификация на основе TOTP (Time-based One-Time Password).
Каждый пользователь может включать и выключать её индивидуально. По умолчанию настройка **выключена**.

## Как это работает

1. **Включение в настройках.** В профиле пользователя есть простой переключатель «вкл/выкл»
   (галочка). Он только меняет персональный флаг `two_factor_enabled`; привязка приложения
   на этом шаге не выполняется. Администратор может переключать 2FA не только себе, но и любому
   пользователю — переключатель доступен на странице профиля любого пользователя.
2. **Привязка при первом входе.** Если у пользователя 2FA включена, но приложение ещё не привязано
   (нет секрета), вход после проверки пароля переходит в режим привязки: показывается QR-код и
   секрет, пользователь сканирует QR приложением-аутентификатором и подтверждает кодом. После этого
   вход завершается.
3. **Обычный вход.** Если 2FA включена и настроена — при входе запрашивается 6-значный код.
   Если выключена — вход как раньше, по паролю.

Технически шаги входа:

1. `POST /signin` проверяет логин/пароль. Если 2FA включена, вместо auth-cookie возвращается
   признак `twoFactorRequired`, флаг `twoFactorConfigured` и короткоживущий `twoFactorToken`.
2. Если приложение ещё не привязано (`twoFactorConfigured = false`), клиент запрашивает QR через
   `POST /signin/2fa/setup` и подтверждает кодом через `POST /signin/2fa/setup/confirm`.
   Если привязано — подтверждает код через `POST /signin/2fa` (приложение уже настроено).
3. После успешного подтверждения открывается сессия и ставится auth-cookie.

## Backend (`datalens-auth`)

### Хранилище / миграция

- [`20261213000000_add_two_factor_auth.ts`](../datalens-auth/src/db/migrations/20261213000000_add_two_factor_auth.ts) —
  добавляет в `auth_users` колонки `two_factor_enabled BOOLEAN NOT NULL DEFAULT FALSE`,
  `two_factor_secret` (активный секрет), `two_factor_pending_secret` (секрет на этапе привязки).
  Дефолт `FALSE` даёт «по умолчанию выключена».
- [`20261214000000_two_factor_default_disabled.ts`](../datalens-auth/src/db/migrations/20261214000000_two_factor_default_disabled.ts) —
  для уже развёрнутых баз: меняет дефолт колонки на `FALSE` и выключает 2FA у пользователей,
  которые её не настраивали (нет подтверждённого секрета).
- [`user.ts`](../datalens-auth/src/db/models/user.ts) — новые колонки в модели.

### TOTP без внешних зависимостей (на `node:crypto`)

- [`totp.ts`](../datalens-auth/src/components/two-factor/totp.ts) — base32 (RFC 4648), HOTP,
  генерация/проверка кода с окном ±1 шаг, построение `otpauth://` URI.
- [`totp.test.ts`](../datalens-auth/src/components/two-factor/totp.test.ts) — тест на эталонных
  векторах RFC 6238.

### Челлендж-токен

- [`token.ts`](../datalens-auth/src/components/two-factor/token.ts) — короткоживущий (5 мин) JWT,
  подтверждающий проверку пароля, но не завершённый второй фактор.

### Сервис и контроллеры

- [`two-factor.ts` (сервис)](../datalens-auth/src/services/auth/two-factor.ts) — статус,
  `enableTwoFactor`/`disableTwoFactor` (только флаг), `beginTwoFactorSetup` (генерация секрета и
  QR для привязки при входе), `confirmTwoFactorSetup`, `verifyTwoFactorSignIn`.
- [`passport.ts`](../datalens-auth/src/components/passport.ts) — при включённой 2FA не выдаёт токены,
  а возвращает признак `twoFactorRequired` и `twoFactorConfigured`.
- [`after-success-auth.ts`](../datalens-auth/src/controllers/auth/after-success-auth.ts) — отдаёт
  челлендж-токен вместо cookie.
- [`begin-two-factor-setup.ts`](../datalens-auth/src/controllers/auth/begin-two-factor-setup.ts),
  [`confirm-two-factor-setup.ts`](../datalens-auth/src/controllers/auth/confirm-two-factor-setup.ts) —
  привязка приложения при входе (QR + подтверждение + открытие сессии).
- [`verify-two-factor.ts`](../datalens-auth/src/controllers/auth/verify-two-factor.ts) — вход по коду
  для уже настроенной 2FA.
- [`two-factor.ts` (users)](../datalens-auth/src/controllers/users/two-factor.ts) — статус и
  переключатель вкл/выкл в настройках.

### Маршруты ([`routes.ts`](../datalens-auth/src/routes.ts))

Вход:
- `POST /signin/2fa` — вход по коду (настроенная 2FA)
- `POST /signin/2fa/setup` — получить QR/секрет для привязки при входе
- `POST /signin/2fa/setup/confirm` — подтвердить привязку кодом и войти

Настройки (своя учётная запись):
- `GET /v1/users/me/2fa` — статус `{enabled, configured}`
- `POST /v1/users/me/2fa/enable` — включить (без привязки)
- `POST /v1/users/me/2fa/disable` — выключить

Управление пользователями (администратор, `Permission.Manage`):
- `GET /v1/management/users/:userId/2fa` — статус пользователя
- `POST /v1/management/users/:userId/2fa/enable` — включить 2FA пользователю
- `POST /v1/management/users/:userId/2fa/disable` — выключить 2FA пользователю

### Конфигурация

- `AUTH_TWO_FACTOR_ISSUER` — имя, отображаемое в приложении-аутентификаторе (по умолчанию `DataLens`).
- `AUTH_TWO_FACTOR_DISABLED` — полное отключение фичи.

Переменные прокинуты в [`docker-compose.yaml`](docker-compose.yaml), [`helm/values.yaml`](helm/values.yaml)
и [`helm/templates/deployment-auth.yaml`](helm/templates/deployment-auth.yaml).

## Frontend (`datalens-ui`)

- SDK:
  - [`auth-schema/auth/actions.ts`](../datalens-ui/src/shared/schema/auth-schema/auth/actions.ts) —
    `signin`, `verifyTwoFactor`, `startTwoFactorSetup`, `confirmTwoFactorSetup` (неаутентифицированные);
  - [`auth/actions.ts`](../datalens-ui/src/shared/schema/auth/actions.ts) —
    `getMyTwoFactorStatus`, `enableMyTwoFactor`, `disableMyTwoFactor`.
- Экран входа [`Signin.tsx`](../datalens-ui/src/ui/units/auth/components/Signin/Signin.tsx):
  при `twoFactorRequired` показывает либо ввод кода (если настроено), либо QR-код и секрет для
  привязки приложения. Состояние и действия — в
  [`signin.ts` (actions)](../datalens-ui/src/ui/units/auth/store/actions/signin.ts),
  [`signin.ts` (reducer)](../datalens-ui/src/ui/units/auth/store/reducers/signin.ts),
  [`signin.ts` (selectors)](../datalens-ui/src/ui/units/auth/store/selectors/signin.ts).
- Настройки в профиле
  [`TwoFactorSettings.tsx`](../datalens-ui/src/ui/units/auth/components/TwoFactorSettings/TwoFactorSettings.tsx) —
  простой переключатель вкл/выкл (без QR); подключён в
  [`UserProfile.tsx`](../datalens-ui/src/ui/units/auth/components/UserProfile/UserProfile.tsx).

## Важные замечания

- **Безопасный ролл-аут**: `two_factor_enabled = FALSE` по умолчанию — второй фактор включается
  пользователем (или администратором) осознанно. Пока секрет не настроен, фактическая проверка
  второго фактора не выполняется; при первом входе после включения предлагается привязать приложение.
- Секрет TOTP хранится в БД в открытом виде — при необходимости можно добавить шифрование
  (в проекте есть [`cipher.ts`](../datalens-auth/src/components/cipher.ts)) и ключ из env.
- **Ограничение**: для LDAP-входа второй фактор сейчас не запрашивается (LDAP-стратегия в
  [`ldap.ts`](../datalens-auth/src/components/ldap.ts) сразу открывает сессию).
- После деплоя нужно применить миграцию: `npm run db:migrate` в `datalens-auth` (в Docker она
  применяется автоматически на старте контейнера).

## Проверка

- `tsc --noEmit` по `datalens-auth` — без ошибок.
- TOTP проверен на векторах RFC 6238 и на живой генерации/верификации кода.
