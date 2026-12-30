# Настройка авторизации через LDAP

Документ описывает подключение входа в DataLens по учётным данным LDAP-каталога
(Active Directory, OpenLDAP, FreeIPA и т.п.), а также объясняет, как после этого
работает выдача прав на дашборды для LDAP-пользователей.

- [1. Как это работает](#1-как-это-работает)
- [2. Предварительные требования](#2-предварительные-требования)
- [3. Переменные окружения](#3-переменные-окружения)
- [4. Настройка в docker-compose](#4-настройка-в-docker-compose)
- [5. Настройка в Helm](#5-настройка-в-helm)
- [6. Примеры для разных каталогов](#6-примеры-для-разных-каталогов)
- [7. Пересборка и применение](#7-пересборка-и-применение)
- [8. Проверка](#8-проверка)
- [9. Права на дашборды для LDAP-пользователей](#9-права-на-дашборды-для-ldap-пользователей)
- [10. Диагностика проблем](#10-диагностика-проблем)
- [11. Безопасность и замечания](#11-безопасность-и-замечания)
- [12. Настройка через интерфейс администратора](#12-настройка-через-интерфейс-администратора)

---

## 1. Как это работает

1. Пользователь вводит логин и пароль на странице входа DataLens.
2. Запрос `POST /signin` уходит в сервис `datalens-auth`.
3. Если включён LDAP, `auth` сначала пробует локальную стратегию (для служебного
   администратора `admin`), а затем — LDAP-стратегию (`passport-ldapauth`).
4. LDAP-стратегия:
   - подключается к каталогу под сервисной учётной записью (`bindDN`);
   - ищет пользователя по `searchBase` + `searchFilter`;
   - проверяет пароль пользователя (bind от его DN);
   - возвращает найденную запись.
5. Запись LDAP преобразуется в профиль (логин, e-mail, имя, фамилия, id).
6. Сервис `auth` **создаёт пользователя в таблице `auth_users`** при первом входе
   (`idp_type = 'ldap'`, `idp_slug = 'ldap'`), либо обновляет существующего,
   и выдаёт ему роль по умолчанию (`datalens.viewer`).
7. Пользователь получает JWT и обычную сессию DataLens.

Ключевой момент: LDAP-пользователь становится полноценной записью в
`auth_users` со своим внутренним `user_id`. Именно `user_id` используется в
таблице `dashboard_permissions`, поэтому LDAP-пользователю можно назначать
права на дашборды так же, как локальному.

> Изменения во фронтенде для этого не требуются: эндпоинт
> `/api/internal/v1/all-users` отдаёт всех пользователей из `auth_users`
> (в том числе LDAP), а профиль текущего пользователя (`getMyUserProfile`)
> возвращает его `login` и `idpType`.

---

## 2. Предварительные требования

- Развёрнутый DataLens (docker-compose или Helm).
- Доступный LDAP-сервер (`ldap://` или `ldaps://`).
- Сервисная учётная запись с правом чтения каталога (bind DN + пароль).
- Известны:
  - `searchBase` — ветка каталога, где лежат пользователи;
  - `searchFilter` — фильтр поиска пользователя;
  - имена атрибутов логина, e-mail, имени и фамилии.
- Для `ldaps://`/TLS — корневой сертификат CA (при самоподписанном сертификате).

Для проверки данных каталога удобно использовать `ldapsearch`:

```bash
ldapsearch -x -H ldap://ldap.example.org:389 \
  -D "cn=admin,dc=example,dc=org" -w "secret" \
  -b "ou=users,dc=example,dc=org" "(uid=ivanov)"
```

---

## 3. Переменные окружения

Все переменные передаются **сервису `auth`**.

| Переменная | Обязательна | Назначение | По умолчанию |
| --- | :---: | --- | --- |
| `AUTH_TYPE` | да | Тип авторизации: `NATIVE` (только локальные) или `LDAP` | `NATIVE` |
| `AUTH_LDAP_URL` | да | Адрес сервера: `ldap://host:389` или `ldaps://host:636` | — |
| `AUTH_LDAP_BIND_DN` | да | DN сервисной учётной записи для поиска | — |
| `AUTH_LDAP_BIND_PASSWORD` | да | Пароль сервисной учётной записи | — |
| `AUTH_LDAP_SEARCH_BASE` | да | База поиска пользователей, напр. `ou=users,dc=example,dc=org` | — |
| `AUTH_LDAP_SEARCH_FILTER` | нет | Фильтр поиска; `{{username}}` подставляется из поля логина | `(uid={{username}})` |
| `AUTH_LDAP_SEARCH_ATTRIBUTES` | нет | Список запрашиваемых атрибутов через запятую | — |
| `AUTH_LDAP_TLS_ENABLED` | нет | Включает TLS-опции (проверку CA) для `ldaps://` | `false` |
| `AUTH_LDAP_TLS_CA_CERT` | нет | Содержимое корневого сертификата CA (PEM) | — |
| `AUTH_LDAP_LOGIN_ATTRIBUTE` | нет | Атрибут логина | `uid` |
| `AUTH_LDAP_EMAIL_ATTRIBUTE` | нет | Атрибут e-mail | `mail` |
| `AUTH_LDAP_FIRST_NAME_ATTRIBUTE` | нет | Атрибут имени | `givenName` |
| `AUTH_LDAP_LAST_NAME_ATTRIBUTE` | нет | Атрибут фамилии | `sn` |
| `AUTH_LDAP_ID_ATTRIBUTE` | нет | Атрибут уникального идентификатора пользователя | `dn` |

Особенности:

- `AUTH_LDAP_SEARCH_FILTER` в docker-compose нельзя задавать через
  значение по умолчанию `${VAR:-...}`, если оно содержит фигурные скобки
  (`{{username}}`). Поэтому по умолчанию значение берётся из кода сервиса.
- Для многострочных PEM-сертификатов используйте `\n` или механизм
  `AUTH_LDAP_TLS_CA_CERT_FILE_PATH` (общий для всех env-переменных сервиса:
  `getEnvVariable` умеет читать `<VAR>_FILE_PATH`).
- Значения `AUTH_LDAP_LOGIN_ATTRIBUTE`/`..._ID_ATTRIBUTE` определяют, что попадёт
  в `auth_users.login` и `auth_users.idp_user_id`.

---

## 4. Настройка в docker-compose

1. Задайте переменные в файле `.env` рядом с `docker-compose.yaml`:

   ```dotenv
   AUTH_TYPE=LDAP
   AUTH_LDAP_URL=ldap://ldap.example.org:389
   AUTH_LDAP_BIND_DN=cn=admin,dc=example,dc=org
   AUTH_LDAP_BIND_PASSWORD=secret
   AUTH_LDAP_SEARCH_BASE=ou=users,dc=example,dc=org
   AUTH_LDAP_SEARCH_FILTER=(uid={{username}})
   AUTH_LDAP_SEARCH_ATTRIBUTES=uid,mail,givenName,sn,cn
   AUTH_LDAP_TLS_ENABLED=false
   AUTH_LDAP_LOGIN_ATTRIBUTE=uid
   AUTH_LDAP_EMAIL_ATTRIBUTE=mail
   AUTH_LDAP_FIRST_NAME_ATTRIBUTE=givenName
   AUTH_LDAP_LAST_NAME_ATTRIBUTE=sn
   AUTH_LDAP_ID_ATTRIBUTE=dn
   ```

2. Убедитесь, что сервис `auth` в `docker-compose.yaml` получает эти переменные.
   Они уже проброшены в блоке `environment` сервиса `auth`:

   ```yaml
   auth:
     environment:
       AUTH_TYPE: ${AUTH_TYPE:-NATIVE}
       AUTH_LDAP_URL: ${AUTH_LDAP_URL:-}
       AUTH_LDAP_BIND_DN: ${AUTH_LDAP_BIND_DN:-}
       AUTH_LDAP_BIND_PASSWORD: ${AUTH_LDAP_BIND_PASSWORD:-}
       AUTH_LDAP_SEARCH_BASE: ${AUTH_LDAP_SEARCH_BASE:-}
       AUTH_LDAP_SEARCH_FILTER: ${AUTH_LDAP_SEARCH_FILTER:-}
       AUTH_LDAP_SEARCH_ATTRIBUTES: ${AUTH_LDAP_SEARCH_ATTRIBUTES:-uid,mail,givenName,sn,cn}
       AUTH_LDAP_TLS_ENABLED: ${AUTH_LDAP_TLS_ENABLED:-false}
       AUTH_LDAP_TLS_CA_CERT: ${AUTH_LDAP_TLS_CA_CERT:-}
       AUTH_LDAP_LOGIN_ATTRIBUTE: ${AUTH_LDAP_LOGIN_ATTRIBUTE:-uid}
       AUTH_LDAP_EMAIL_ATTRIBUTE: ${AUTH_LDAP_EMAIL_ATTRIBUTE:-mail}
       AUTH_LDAP_FIRST_NAME_ATTRIBUTE: ${AUTH_LDAP_FIRST_NAME_ATTRIBUTE:-givenName}
       AUTH_LDAP_LAST_NAME_ATTRIBUTE: ${AUTH_LDAP_LAST_NAME_ATTRIBUTE:-sn}
       AUTH_LDAP_ID_ATTRIBUTE: ${AUTH_LDAP_ID_ATTRIBUTE:-dn}
   ```

3. **Важно:** переменную `AUTH_TYPE` получает только сервис `auth`. У сервисов
   `control-api` и `data-api` значение `AUTH__TYPE` жёстко зафиксировано как
   `NATIVE` — они поддерживают только `NONE/ZITADEL/NATIVE` и проверяют
   JWT по публичному ключу сервиса `auth`. Менять его на `LDAP` **нельзя**.

---

## 5. Настройка в Helm

1. В `helm/values.yaml` задайте параметры в секции `features.auth`:

   ```yaml
   features:
     auth:
       enabled: true
       type: LDAP
       ldap:
         enabled: true
         url: 'ldap://ldap.example.org:389'
         bind_dn: 'cn=admin,dc=example,dc=org'
         bind_password: 'secret'
         search_base: 'ou=users,dc=example,dc=org'
         search_filter: '(uid={{username}})'
         search_attributes: 'uid,mail,givenName,sn,cn'
         tls_enabled: false
         tls_ca_cert: null
         login_attribute: uid
         email_attribute: mail
         first_name_attribute: givenName
         last_name_attribute: sn
         id_attribute: dn
   ```

2. Шаблон `helm/templates/deployment-auth.yaml` сам пробросит переменные в
   контейнер `datalens-auth` при `features.auth.ldap.enabled=true`.

3. Для хранения пароля сервисной учётной записи рекомендуется использовать
   Kubernetes Secret, а не открытый `values.yaml`:

   ```yaml
   env:
     - name: AUTH_LDAP_BIND_PASSWORD
       valueFrom:
         secretKeyRef:
           name: ldap-bind-secret
           key: password
   ```

---

## 6. Примеры для разных каталогов

### Active Directory

```dotenv
AUTH_TYPE=LDAP
AUTH_LDAP_URL=ldaps://dc01.corp.local:636
AUTH_LDAP_BIND_DN=CN=svc-datalens,OU=Service,DC=corp,DC=local
AUTH_LDAP_BIND_PASSWORD=SuperSecret
AUTH_LDAP_SEARCH_BASE=OU=Users,DC=corp,DC=local
AUTH_LDAP_SEARCH_FILTER=(sAMAccountName={{username}})
AUTH_LDAP_SEARCH_ATTRIBUTES=sAMAccountName,mail,givenName,sn,displayName
AUTH_LDAP_TLS_ENABLED=true
AUTH_LDAP_TLS_CA_CERT=-----BEGIN CERTIFICATE-----\n...\n-----END CERTIFICATE-----
AUTH_LDAP_LOGIN_ATTRIBUTE=sAMAccountName
AUTH_LDAP_EMAIL_ATTRIBUTE=mail
AUTH_LDAP_FIRST_NAME_ATTRIBUTE=givenName
AUTH_LDAP_LAST_NAME_ATTRIBUTE=sn
AUTH_LDAP_ID_ATTRIBUTE=dn
```

> В AD логин обычно хранится в `sAMAccountName`, а уникальный идентификатор —
> `objectGUID` или `dn`. `dn` проще и стабилен для одной площадки.

### OpenLDAP

```dotenv
AUTH_TYPE=LDAP
AUTH_LDAP_URL=ldap://ldap.example.org:389
AUTH_LDAP_BIND_DN=cn=admin,dc=example,dc=org
AUTH_LDAP_BIND_PASSWORD=secret
AUTH_LDAP_SEARCH_BASE=ou=users,dc=example,dc=org
AUTH_LDAP_SEARCH_FILTER=(uid={{username}})
AUTH_LDAP_SEARCH_ATTRIBUTES=uid,mail,givenName,sn,cn
AUTH_LDAP_LOGIN_ATTRIBUTE=uid
AUTH_LDAP_EMAIL_ATTRIBUTE=mail
AUTH_LDAP_FIRST_NAME_ATTRIBUTE=givenName
AUTH_LDAP_LAST_NAME_ATTRIBUTE=sn
AUTH_LDAP_ID_ATTRIBUTE=dn
```

### FreeIPA / 389 Directory Server

```dotenv
AUTH_TYPE=LDAP
AUTH_LDAP_URL=ldaps://ipa.example.org:636
AUTH_LDAP_BIND_DN=uid=svc-datalens,cn=sysaccounts,cn=etc,dc=example,dc=org
AUTH_LDAP_BIND_PASSWORD=secret
AUTH_LDAP_SEARCH_BASE=cn=users,cn=accounts,dc=example,dc=org
AUTH_LDAP_SEARCH_FILTER=(uid={{username}})
AUTH_LDAP_SEARCH_ATTRIBUTES=uid,mail,givenName,sn,cn
AUTH_LDAP_TLS_ENABLED=true
AUTH_LDAP_TLS_CA_CERT=-----BEGIN CERTIFICATE-----\n...\n-----END CERTIFICATE-----
```

---

## 7. Пересборка и применение

Правки затрагивают код сервиса `datalens-auth`, поэтому нужно пересобрать и
запушить его образ (скрипты лежат в родительском каталоге `datalens-fork`):

```bash
# из ~/datalens-fork
./rebuild-simple-images.sh     # пересоберёт datalens-auth, datalens-us, datalens-meta-manager, datalens-ui
```

Затем примените новую конфигурацию:

```bash
# docker-compose
docker compose pull auth
docker compose up -d auth

# Helm
helm upgrade <release> ./helm -f ./helm/values.yaml
```

> Если используется общий реестр `ghcr.io/blshark2008`, образы собираются и
> пушатся скриптом автоматически.

---

## 8. Проверка

1. Откройте UI и войдите под учётными данными LDAP-пользователя.
2. Проверьте, что пользователь появился в БД `pg-auth-db`:

   ```bash
   docker exec -it datalens-postgres psql -U pg-user -d pg-auth-db \
     -c "SELECT user_id, login, email, first_name, last_name, idp_type, idp_slug \
         FROM auth_users WHERE idp_type = 'ldap';"
   ```

   Ожидается строка с `idp_type = ldap` и заполненным `login`.

3. Проверьте, что пользователь виден в API списка пользователей:

   ```bash
   curl -s http://localhost:8080/api/internal/v1/all-users | grep -i "ldap"
   ```

4. Убедитесь, что роль по умолчанию назначена:

   ```bash
   docker exec -it datalens-postgres psql -U pg-user -d pg-auth-db \
     -c "SELECT u.login, r.role FROM auth_users u \
         JOIN auth_roles r ON r.user_id = u.user_id \
         WHERE u.idp_type = 'ldap';"
   ```

---

## 9. Права на дашборды для LDAP-пользователей

После первого входа LDAP-пользователь получает внутренний `user_id`, поэтому
работает стандартный сценарий выдачи прав:

1. Администратор открывает раздел **«Права на дашборды»**.
2. В списке пользователей выбирает LDAP-пользователя (он отображается по
   логину/имени, как локальный).
3. Назначает дашборд и уровень доступа (`Просмотр` / `Редактирование`).
4. Права сохраняются в таблице `dashboard_permissions` по `user_id`.
5. LDAP-пользователь видит назначенные дашборды в списке «Дашборды».

Пример назначения на уровне БД (в БД `pg-us-db`):

```sql
INSERT INTO dashboard_permissions (user_id, entry_id, access_level, granted_by)
VALUES (<user_id_ldap>, <entry_id>, 'view', <admin_user_id>)
ON CONFLICT (user_id, entry_id)
DO UPDATE SET access_level = EXCLUDED.access_level, granted_at = NOW();
```

> Если логин LDAP-пользователя совпадает с логином локального пользователя,
> в интерфейсе сопоставление идёт по логину, поэтому возможна неоднозначность.
> Во избежание этого используйте уникальные логины в каталоге.

---

## 10. Диагностика проблем

| Симптом | Причина | Решение |
| --- | --- | --- |
| Вход локального `admin` перестал работать | Неверный `AUTH_TYPE` или сбой LDAP-стратегии | Локальная стратегия остаётся первой в списке; проверьте логи `auth` |
| Всегда ошибка входа | Неверные `BIND_DN`/пароль | Проверьте bind через `ldapsearch` |
| Пользователь не находится | Неверные `searchBase`/`searchFilter` | Уточните фильтр; для AD — `sAMAccountName` |
| Ошибка TLS/сертификата | `ldaps://` без доверенного CA | Задайте `AUTH_LDAP_TLS_CA_CERT` или `AUTH_LDAP_TLS_ENABLED=false` для отладки |
| Пользователь создаётся, но без e-mail/ФИО | Атрибуты не запрошены | Добавьте их в `AUTH_LDAP_SEARCH_ATTRIBUTES` и укажите `*_ATTRIBUTE` |
| Не виден в «Права на дашборды» | Пользователь ещё ни разу не входил | Попросите его войти — запись появится в `auth_users` |
| Сервис `auth` не стартует | Задан `AUTH_TYPE=LDAP` без `AUTH_LDAP_URL` | LDAP включается только при заполненном URL; проверьте переменные |

Логи сервиса `auth`:

```bash
docker logs -f datalens-auth
```

Ищите метки `LDAP_SIGNIN`, `LDAP_SIGNIN_SUCCESS`, `AUTH_ERROR`.

---

## 11. Безопасность и замечания

- Используйте выделенную сервисную учётную запись с правом **только чтения**
  каталога.
- Для продакшена предпочтителен `ldaps://` (или `starttls`) с проверкой CA.
- Не храните `AUTH_LDAP_BIND_PASSWORD` в открытом виде: применяйте `.env`,
  Docker secrets или Kubernetes Secret.
- Пароли LDAP-пользователей в DataLens не сохраняются — проверка происходит в
  каталоге; в `auth_users.password` для LDAP-пользователей остаётся `NULL`.
- Роль по умолчанию настраивается переменной сервиса `auth`
  (`defaultRole`, по умолчанию `datalens.viewer`). При необходимости выдайте
  LDAP-пользователям более высокие роли через штатное управление ролями.
- `AUTH_TYPE` относится только к сервису `auth`. Для `control-api`/`data-api`
  тип остаётся `NATIVE`.

---

## 12. Настройка через интерфейс администратора

Начиная с этой версии параметры подключения AD/LDAP (в т.ч. LDAPS) можно задавать
прямо в интерфейсе администратора, без правки переменных окружения и перезапуска.

1. Войдите как администратор инстанса (локальный `admin`).
2. Откройте **Настройки → вкладка «AD / LDAPS»** (страница `/settings/ad`).
3. Заполните параметры подключения:
   - **Включить авторизацию через AD** — переключатель вкл/выкл;
   - **Адрес сервера** — например `ldaps://dc.example.org:636`;
   - **DN сервисной учётной записи** и **пароль**;
   - **База поиска** и **фильтр поиска** (для AD обычно `(sAMAccountName=username)`);
   - **Запрашиваемые атрибуты** и сопоставление атрибутов (логин, e-mail, имя,
     фамилия, идентификатор);
   - **Проверять сертификат TLS (CA)** и **корневой сертификат CA (PEM)** — для
     самоподписанных сертификатов.
4. Нажмите **Сохранить**.

Особенности:

- Настройки сохраняются на сервере в таблице `auth_ad_settings` (БД `pg-auth-db`),
  поэтому применяются **без перезапуска** сервисов.
- Сервис `datalens-auth` читает эти настройки при каждом входе, поэтому включение
  и выключение AD-авторизации действует сразу. Локальная авторизация (служебный
  `admin`) продолжает работать всегда.
- Пароль сервисной учётной записи **не возвращается** в интерфейс; чтобы изменить
  его, введите новый. Пустое поле сохраняет текущий пароль.
- Значения из интерфейса имеют приоритет над переменными окружения
  `AUTH_LDAP_*`. Если строка настроек в БД отсутствует, используются значения из
  переменных окружения (обратная совместимость).
- Для входа по `ldaps://` с самоподписанным сертификатом включите проверку CA и
  вставьте корневой сертификат, либо оставьте проверку выключенной для отладки.
