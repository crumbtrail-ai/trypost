<?php

namespace App\Http\Middleware;

use Closure;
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
            Auth::onceUsingId($request->header('X-Crumbtrail-Run-As'));
        }
        $response = $next($request);
        if (self::$request !== null && Auth::hasUser()) {
            $response->headers->set('X-Crumbtrail-User', (string) Auth::id());
        }
        self::$request = null;

        return $response;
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
