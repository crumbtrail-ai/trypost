<?php

namespace App\Http\Middleware;

use Closure;
use Illuminate\Database\Eloquent\Model;
use Illuminate\Foundation\Http\Middleware\ValidateCsrfToken;
use Illuminate\Http\Request;
use Illuminate\Support\Facades\Auth;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Log;
use Throwable;

/**
 * Says in each answer who was signed in, so that Crumbtrail can replay a recorded request as the same person on a private copy.
 * Install: save as app/Http/Middleware/CrumbtrailIdentity.php and add this line to withMiddleware() in bootstrap/app.php:
 *     $middleware->append(\App\Http\Middleware\CrumbtrailIdentity::class);
 * Add the file before "composer install" or "composer dump-autoload" runs in the build of the app's image. An app whose list of
 * classes was made earlier and is fixed does not find it: then run "composer dump-autoload" again, or put this line at the top of
 * bootstrap/app.php, and one like it for each other file of Crumbtrail's:
 *     require_once __DIR__.'/../app/Http/Middleware/CrumbtrailIdentity.php';
 *
 * Where real people use the app this file does one thing: it adds that header, which the recorder takes off again. It saves
 * nothing, asks the database nothing and changes nothing else. (CrumbtrailTracing.php beside it is optional and does more.)
 *
 * Running as someone else happens on a private copy only. It needs both of these, see onCopy():
 *   1. The app's environment holds CRUMBTRAIL_REPLAY_KEY, 32 characters or more, and the request sends the same key.
 *   2. The app's database holds the mark that Crumbtrail writes into a private copy when it makes one: a digest of that key
 *      in crumbtrail_scan.copy_mark. Crumbtrail never writes to a live database, so a key set there by mistake opens nothing.
 * Never set the key where real people use the app all the same: the log says so when it is set.
 */
final class CrumbtrailIdentity
{
    private static ?string $request = null;

    private static bool $onCopy = false;

    public function handle(Request $request, Closure $next)
    {
        self::warnOfKey();
        // The recorder gives each request an id, after any that a caller sent. Whatever has another form is no id.
        $sent = explode(',', implode(',', $request->headers->all('X-Crumbtrail-Request')));
        $id = trim(end($sent));
        $recorded = preg_match('/^[0-9a-f]{1,16}\.[0-9]{1,20}$/D', $id) === 1;
        $replayed = preg_match('/^s\.[0-9]{1,18}$/D', $id) === 1 && self::onCopy();
        self::$request = $recorded || $replayed ? $id : null;
        if ($replayed && $request->hasHeader('X-Crumbtrail-Run-As') && hash_equals(self::key(), (string) $request->header('X-Crumbtrail-Replay-Key'))) {
            ValidateCsrfToken::except('*');   // the recorded form token belongs to a session that is not here
            self::runAs((string) $request->header('X-Crumbtrail-Run-As'));
        }
        $usual = Auth::getDefaultDriver();
        $response = $next($request);
        if (self::$request !== null && Auth::hasUser()) {
            $response->headers->set('X-Crumbtrail-User', self::who($usual));
        }
        self::$request = null;

        return $response;
    }

    /**
     * Who is signed in: the id; the guard where the route asked another than the usual one, since an admin 1 is not the user 1; and
     * where an API key signed them in, a mark of which of their keys it was: twelve characters of a digest of its number, never
     * anything that opens the app. `12`, `12 @admin`, `12 @api #3fa9c1d2e4b5`.
     */
    private static function who(string $usual): string
    {
        $user = Auth::user();
        $guard = Auth::getDefaultDriver();
        $who = (string) Auth::id();
        try {
            $key = self::keyNumber($user);
        } catch (Throwable) {
            $key = null;
        }

        return $who.($guard === $usual ? '' : " @$guard").($key === null ? '' : ' #'.self::mark($key));
    }

    private static function mark(string $key): string
    {
        return substr(hash('sha256', $key), 0, 12);
    }

    /** The number of the API key that signed this user in (Passport's or Sanctum's), if one did. */
    private static function keyNumber(object $user): ?string
    {
        if (array_intersect(['Laravel\\Passport\\HasApiTokens', 'Laravel\\Sanctum\\HasApiTokens'], class_uses_recursive($user)) === []) {
            return null;
        }
        $key = method_exists($user, 'currentAccessToken') ? $user->currentAccessToken() : $user->token();
        $number = match (true) {
            $key instanceof Model => $key->getKey(),
            is_a($key, 'Laravel\\Passport\\AccessToken') => $key->oauth_access_token_id,
            default => null,   // a session in a browser, that stands for a key
        };

        return $number === null ? null : (string) $number;
    }

    /** On a private copy only: signs in whoever `who` named, for this one request. */
    private static function runAs(string $who): void
    {
        if (preg_match('/^(.+?)(?: @(\S+))?(?: #([0-9a-f]{12}))?$/D', $who, $named) !== 1) {
            return;
        }
        $id = $named[1];
        $name = ($named[2] ?? '') === '' ? Auth::getDefaultDriver() : $named[2];
        $mark = $named[3] ?? '';
        $provider = fn (string $guard) => config("auth.guards.$guard.provider");
        // What the usual session says of them stays true beside a guard for the same people.
        if ($mark === '' && in_array($provider($name), [null, $provider(Auth::getDefaultDriver())], true)) {
            Auth::onceUsingId($id);
        }
        $guard = Auth::guard($name);
        if ($mark === '' && method_exists($guard, 'onceUsingId')) {
            $guard->onceUsingId($id);

            return;
        }
        $users = Auth::createUserProvider($provider($name) ?? $provider(Auth::getDefaultDriver()));
        $user = $users?->retrieveById($id);
        if ($user === null) {
            return;
        }
        $key = match (true) {
            $mark === '' => null,
            in_array('Laravel\\Passport\\HasApiTokens', class_uses_recursive($user), true) => self::passportKey($id, $mark),
            in_array('Laravel\\Sanctum\\HasApiTokens', class_uses_recursive($user), true) => $user->tokens()->cursor()->first(fn ($key) => self::mark((string) $key->getKey()) === $mark),
            default => null,
        };
        if ($key !== null) {
            $user->withAccessToken($key);
        }
        if (method_exists($guard, 'setUser')) {
            $guard->setUser($user);
        }
    }

    private static function passportKey(string $id, string $mark): ?object
    {
        $row = \Laravel\Passport\Passport::token()->newQuery()->where('user_id', $id)->cursor()->first(fn ($key) => self::mark((string) $key->getKey()) === $mark);
        if ($row === null || ! class_exists('Laravel\\Passport\\AccessToken')) {
            return $row;
        }

        return new \Laravel\Passport\AccessToken(['oauth_access_token_id' => $row->getKey(), 'oauth_client_id' => $row->client_id, 'oauth_user_id' => $row->user_id, 'oauth_scopes' => $row->scopes ?? []]);
    }

    /** The id of the request that is served now, if the recorder or a replay gave it one. */
    public static function request(): ?string
    {
        return self::$request;
    }

    /** Whether this app runs on a private copy for a replay. Without a key the database is not asked. */
    public static function onCopy(): bool
    {
        if (self::$onCopy || self::key() === '') {
            return self::$onCopy;
        }
        try {
            // First whether the table is there: a statement that fails would end a transaction that the app has open.
            return self::$onCopy = DB::connection()->getDriverName() === 'pgsql'
                && DB::scalar("select to_regclass('crumbtrail_scan.copy_mark') is not null", [], false)
                && DB::selectFromWriteConnection('select 1 from crumbtrail_scan.copy_mark where key_digest = ?', [hash('sha256', self::key())]) !== [];
        } catch (Throwable) {
            return false;
        }
    }

    /** The key of a replay. One short enough to be guessed is none. */
    private static function key(): string
    {
        $key = (string) getenv('CRUMBTRAIL_REPLAY_KEY');

        return strlen($key) < 32 ? '' : $key;
    }

    /** Says loudly that a key is set: when the app starts, and at most once an hour where each request starts it. */
    public static function warnOfKey(): void
    {
        static $asked = false;
        $said = storage_path('framework/crumbtrail-key-is-set');
        if ($asked || (string) getenv('CRUMBTRAIL_REPLAY_KEY') === '' || (PHP_SAPI !== 'cli' && @filemtime($said) > time() - 3600)) {
            return;
        }
        $asked = true;
        @touch($said);
        Log::critical('CRUMBTRAIL_REPLAY_KEY is set for this app. That belongs only on a private copy made by Crumbtrail. If real people use this app, remove it now.');
    }
}
