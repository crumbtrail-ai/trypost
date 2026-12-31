<?php

namespace App\Http\Middleware;

use Closure;
use Illuminate\Console\Events\CommandFinished;
use Illuminate\Console\Events\CommandStarting;
use Illuminate\Database\Connection;
use Illuminate\Database\Events\TransactionBeginning;
use Illuminate\Database\Events\TransactionCommitting;
use Illuminate\Database\PostgresConnection;
use Illuminate\Http\Request;
use Illuminate\Mail\Events\MessageSending;
use Illuminate\Mail\MailManager;
use Illuminate\Queue\Events\JobExceptionOccurred;
use Illuminate\Queue\Events\JobProcessed;
use Illuminate\Queue\Events\JobProcessing;
use Illuminate\Queue\Queue;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Event;
use Illuminate\Support\Facades\Log;
use PDO;
use Throwable;

/**
 * Optional, beside CrumbtrailIdentity.php: writes the id of each request beside what it saves in the database, so the rows that
 * a request, its jobs and the scheduled commands changed are known for certain. Without it Crumbtrail tells by the time.
 *
 * It changes how the app behaves, where real people use it too. Decide on these before you install it:
 *   - A single insert, update or delete that the app sends outside a transaction gets a transaction of its own, which is two
 *     more short trips to the database for each: 0.3 ms with the database on the same machine, 0.8 ms with 24 saves at once
 *     on a busy one (medians, measured 2026-12-26). It commits or fails exactly as before.
 *   - Each transaction of the app's ends with one more statement, which writes the request's id into the database's change log.
 *   - The app's Postgres connection is an object of the class below. If the app has set a connection class of its own, that one
 *     stays, and only what is saved in a transaction is tied to its request.
 *   - A queued job carries the id of the request that queued it. A scheduled command is written down by its name.
 * Reads are not touched. A request that did not come through the recorder is not touched at all.
 *
 * Install: save as app/Http/Middleware/CrumbtrailTracing.php and add this line in bootstrap/app.php after the one for identity:
 *     $middleware->append(\App\Http\Middleware\CrumbtrailTracing::class);
 * and, for queue workers and scheduled commands, this one before ->create():
 *     ->booted([\App\Http\Middleware\CrumbtrailTracing::class, 'listen'])
 * If the app then does not start because the class is not found or the callback is not callable, its list of classes was made before
 * this file was there: see "Install" in CrumbtrailIdentity.php.
 */
final class CrumbtrailTracing
{
    /** What is under way: a request, a job or a command. */
    private static ?string $request = null;

    private static bool $listening = false;

    private static ?bool $canMark = null;

    /** How long a statement of ours may take in the app's request before it is given up. It takes under a millisecond. */
    private const MARK_WITHIN = '250ms';

    /** After a mark that could not be written, none is tried for this many seconds. */
    private const REST = 60;

    /** In the app's storage/framework: one line for each mark that could not be written. */
    public const NOT_WRITTEN = 'crumbtrail-marks-not-written';

    private static ?bool $rests = null;

    /** What was under way before each job that runs now: a job may run inside a request. */
    private static array $before = [];

    /** The names of the jobs that were queued while this request was answered. */
    private static array $queued = [];

    /** Has the app tell what it does by itself. Called once: at the start of the app, or else by the first request. */
    public static function listen(): void
    {
        if (self::$listening) {
            return;
        }
        self::$listening = true;
        CrumbtrailIdentity::warnOfKey();
        Event::listen(TransactionCommitting::class, [self::class, 'mark']);
        Event::listen(TransactionBeginning::class, function (TransactionBeginning $began) {
            $db = $began->connection;
            if ($db->getDriverName() === 'pgsql' && $db->transactionLevel() === 1 && $sql = self::numbered($db->getPdo())) {
                $db->getPdo()->exec($sql);
            }
        });
        // A save outside a transaction gets one of its own (CrumbtrailConnection below), so it carries the id too.
        if (Connection::getResolver('pgsql') === null) {
            Connection::resolverFor('pgsql', fn (...$with) => new CrumbtrailConnection(...$with));
            foreach (DB::getConnections() as $name => $open) {
                $open->getDriverName() === 'pgsql' && DB::purge($name);   // opened before this line: opened again, as ours
            }
        }
        // A job takes along the id of what queued it, and what it saves is marked with that id and ".j".
        Queue::createPayloadUsing(function ($connection, $queue, $payload) {
            self::$queued[] = $payload['displayName'] ?? '?';

            return self::$request === null ? [] : ['crumbtrail' => preg_replace('/\.j$/', '', self::$request)];
        });
        Event::listen(JobProcessing::class, function (JobProcessing $starts) {
            self::$before[] = self::$request;
            self::name(self::carried($starts->job->payload()['crumbtrail'] ?? null));
        });
        Event::listen([JobProcessed::class, JobExceptionOccurred::class], function () {
            self::ran();
            self::name(array_pop(self::$before));
        });
        // In a replay mail goes to a server beside the copy that delivers none of it. Nowhere but on a private copy: a live app
        // with this setting mails as ever.
        if ($messages = (string) getenv('CRUMBTRAIL_MESSAGES')) {
            app()->resolving('mail.manager', fn (MailManager $mail) => self::mailTo($messages));
            app()->resolved('mail.manager') && self::mailTo($messages) && app('mail.manager')->forgetMailers();
        }
        // A command that nobody's request started is named. Those that only run others are not. What it was called with is never
        // written, since a password may be in it: " ..." says that there was something.
        Event::listen(CommandStarting::class, function (CommandStarting $starts) {
            self::rest($starts);
            if ($starts->command === 'queue:work' && ! $starts->input->hasParameterOption('--queue') && CrumbtrailIdentity::onCopy()) {
                self::everyQueue();
            }
            if (self::$request === null && ! preg_match('/^(queue|horizon|schedule)\b/', (string) $starts->command)) {
                $run = 't'.dechex(time()).'-'.getmypid().'.';   // when it began, and which one of those it is
                $alone = trim((string) $starts->input, "' ") === $starts->command;
                $named = $starts->command.($alone ? '' : ' ...');
                self::name($run.$named);
                // On a private copy a command that works by the clock, beside the app, waits for as long as the copy is there.
                while (strlen((string) getenv('CRUMBTRAIL_REPLAY_KEY')) >= 32 && in_array($named, explode("\n", (string) getenv('CRUMBTRAIL_HOLD')), true)) {
                    sleep(3600);
                }
            }
        });
        Event::listen(CommandFinished::class, function () {
            str_starts_with((string) self::$request, 't') && self::$before === [] && self::name(null);
        });
    }

    public function handle(Request $request, Closure $next)
    {
        self::listen();
        self::name($id = CrumbtrailIdentity::request());
        self::$queued = self::$before = [];
        $replayed = str_starts_with((string) $id, 's.');
        // On a private copy the whole connection is named, so what is saved outside a transaction is tied to its request too, and
        // its new rows get the same numbers in every run.
        if ($replayed) {
            DB::statement("select pg_logical_emit_message(false, 'crumbtrail:request', ?), set_config('crumbtrail.request', ?, false)", [$id, $id]);
            config(['session.lottery' => [0, 100]]);   // which request clears away old sessions is left to chance
        }
        $response = $next($request);
        if ($id !== null && self::$queued !== []) {
            // The recorder is told how many, and takes this off again. A replay is told which.
            $response->headers->set('X-Crumbtrail-Queued', $replayed ? implode(',', self::$queued) : (string) count(self::$queued));
        }

        return $response;
    }

    /** Has the app's mail go to the server at `$place`, each with what it was sent for, if this is a private copy. */
    private static function mailTo(string $place): bool
    {
        if (! CrumbtrailIdentity::onCopy()) {
            return false;
        }
        [$host, $port] = explode(':', $place);
        foreach (config('mail.mailers', []) as $name => $mailer) {
            if (in_array($mailer['transport'] ?? '', ['smtp', 'sendmail', 'mail'], true)) {
                config(["mail.mailers.$name" => ['transport' => 'smtp', 'host' => $host, 'port' => (int) $port]]);
            }
        }
        Event::listen(MessageSending::class, function (MessageSending $sends) {
            self::$request === null || $sends->message->getHeaders()->addTextHeader('X-Crumbtrail-Request', self::$request);
        });

        return true;
    }

    /**
     * An image that holds all of an app starts its workers and its scheduler beside the web server. On a private copy a check runs the
     * jobs of each request itself, right after it: these would take them away at moments of their own. They wait for as long as the
     * copy is there, so that whatever watches over them starts no others.
     */
    private static function rest(CommandStarting $starts): void
    {
        if (! in_array('*workers', explode("\n", (string) getenv('CRUMBTRAIL_HOLD')), true) || ! CrumbtrailIdentity::onCopy()) {
            return;
        }
        $command = (string) $starts->command;
        if ($command === 'schedule:run') {
            exit(0);   // a clock outside starts it again each minute
        }
        $ends = $starts->input->hasParameterOption(['--once', '--stop-when-empty']);
        while (in_array($command, ['horizon', 'horizon:supervisor', 'horizon:work', 'queue:listen', 'schedule:work'], true) || ($command === 'queue:work' && ! $ends)) {
            sleep(3600);
        }
    }

    /**
     * On a private copy one worker stands for all of the app's workers. Laravel has one that is told no queue work on the usual one
     * alone; here it works on each queue that holds a job, and on each that Horizon is told of, since a job may queue another there.
     */
    private static function everyQueue(): void
    {
        try {
            $name = config('queue.default');
            $of = config("queue.connections.$name", []);
            $usual = $of['queue'] ?? 'default';
            $held = match ($of['driver'] ?? '') {
                'redis' => array_map(fn ($key) => preg_match('/queues:(.+?)(:(delayed|reserved|notify))?$/D', (string) $key, $is) ? $is[1] : null, app('redis')->connection($of['connection'] ?? null)->keys('queues:*')),
                'database' => DB::connection($of['connection'] ?? null)->table($of['table'] ?? 'jobs')->distinct()->pluck('queue')->all(),
                default => [],
            };
            $horizon = collect([config('horizon.defaults', []), ...array_values(config('horizon.environments', []))])->flatMap(fn ($all) => array_column($all, 'queue'))->flatten()->all();
            app('queue')->connection($name);   // made now, while its usual queue is the app's own: a job that names none goes there as ever
            config(["queue.connections.$name.queue" => implode(',', array_unique(array_filter([$usual, ...$held, ...$horizon], 'is_string')))]);
        } catch (Throwable $why) {
            Log::warning('Crumbtrail: this copy works on the usual queue only: '.$why->getMessage());
        }
    }

    /**
     * On the spare app of a scan only: writes down which files were loaded when a job ends, for the request that queued it,
     * in the form the plug for requests writes (app-hooks/php/crumbtrail_files_ran.php). A change in a job's code is then
     * known to be reached by that request, also in a job that a job queued.
     */
    private static function ran(): void
    {
        $dir = (string) getenv('CRUMBTRAIL_FILES_RAN_DIR');
        $id = (string) preg_replace('/\.j$/', '', (string) self::$request);
        if ($dir === '' || preg_match('/^(s\.[0-9]{1,18}|[0-9a-f]{1,64})$/', $id) !== 1) {
            return;
        }
        $files = implode("\n", get_included_files())."\n";
        $set = md5($files);
        if (! is_file("$dir/$set.set")) {
            $part = "$dir/$set.".getmypid().'.part';
            if (@file_put_contents($part, $files) !== false) {
                @rename($part, "$dir/$set.set");
            }
        }
        @file_put_contents("$dir/ran.log", "$id $set\n", FILE_APPEND | LOCK_EX);
    }

    /**
     * Says what is under way from here on. Where outside calls go through the recorder's own web proxy, or in a replay
     * through the one that answers in their place, that proxy is told too: as its user name, which it passes to nobody.
     */
    private static function name(?string $what): void
    {
        self::$request = $what;
        if ($proxy = (string) getenv('CRUMBTRAIL_OUTSIDE_PROXY')) {
            $told = $what === null ? $proxy : str_replace('://', '://'.rawurlencode($what).':x@', $proxy);
            foreach (['HTTP_PROXY', 'HTTPS_PROXY', 'http_proxy', 'https_proxy'] as $setting) {
                putenv("$setting=$told");
                $_SERVER[$setting] = $told;
            }
        }
    }

    /**
     * The statement that writes the id into the database's own change log, as part of the transaction it is sent in. At the end of
     * one, so a transaction that saved nothing is left as it is.
     */
    public static function marker(PDO $to, bool $ends = false): string
    {
        return "select pg_logical_emit_message(true, 'crumbtrail:request', ".$to->quote((string) self::$request).') where '
            .($ends ? 'txid_current_if_assigned() is not null' : 'not pg_is_in_recovery()');
    }

    /**
     * Marks a transaction of the app's right before it is committed. Not where it begins: the app may want to set its isolation
     * level, which the database allows only before any other statement. Postgres only.
     */
    public static function mark(TransactionCommitting $ends): void
    {
        $db = $ends->connection;
        if (self::$request === null || $db->getDriverName() !== 'pgsql' || $db->pretending() || ! self::canMark($pdo = $db->getPdo())) {
            return;
        }
        try {
            $pdo->exec('savepoint crumbtrail_mark; '.self::within(self::marker($pdo, true)).'; release savepoint crumbtrail_mark');
        } catch (Throwable $why) {
            $code = (string) $why->getCode();
            if ($code === '25P02') {
                return;   // something failed in it before, and the commit undoes it as ever
            }
            if (str_starts_with($code, '40')) {
                $pdo->inTransaction() && $pdo->rollBack();
                throw $why;   // it could not have been committed either: a conflict with another one, which the app hears of as ever
            }
            try {
                // The app's save comes first: its transaction is put back as it was, and is committed without the mark.
                $pdo->exec('rollback to savepoint crumbtrail_mark; release savepoint crumbtrail_mark');
            } catch (Throwable) {
                // The connection is gone: the commit says so, as it would without us.
            }
            self::rests($why);
        }
    }

    /**
     * A statement of ours, given MARK_WITHIN to end and no longer, however long the app lets its own statements take. What the app
     * had set is put back before its next statement. For a transaction that is open.
     */
    public static function within(string $ours): string
    {
        return "select set_config('crumbtrail.waits', current_setting('statement_timeout'), true); set local statement_timeout to '".self::MARK_WITHIN."'; "
            .$ours."; select set_config('statement_timeout', current_setting('crumbtrail.waits'), true)";
    }

    /** False for a minute after a mark was refused or took too long: the app pays for that once, not on every save. */
    public static function mayMark(): bool
    {
        if (self::$rests === null) {
            clearstatcache(true, $file = storage_path('framework/'.self::NOT_WRITTEN));
            self::$rests = ($at = @filemtime($file)) !== false && time() - $at < self::REST;
        }

        return ! self::$rests;
    }

    /**
     * A mark could not be written. Counted, one line with the time and the database's code for it (never its words, which may
     * hold a value), and not tried again for a minute. A lost connection is not counted: that is the app's to see.
     */
    public static function rests(Throwable $why): void
    {
        $code = (string) $why->getCode();
        if (preg_match('/^(08|57P|HY)/', $code) === 1) {
            return;
        }
        self::$rests = true;
        self::$canMark = false;
        @unlink(storage_path('framework/crumbtrail-can-mark'));
        $file = storage_path('framework/'.self::NOT_WRITTEN);
        if ((int) @filesize($file) < 65536) {
            @file_put_contents($file, date('c').' '.preg_replace('/[^0-9A-Za-z]/', '', $code)."\n", FILE_APPEND | LOCK_EX);
        } else {
            @touch($file);
        }
    }

    /** Whether this database lets the app write such a mark. Tried once, in a way that leaves the app's transaction as it was. */
    private static function canMark(PDO $pdo): bool
    {
        $can = storage_path('framework/crumbtrail-can-mark');
        if (self::$canMark ??= is_file($can) ?: null) {
            return true;
        }
        if (self::$canMark === null && ! self::mayMark()) {
            return false;
        }
        if (self::$canMark === null) {
            try {
                $pdo->exec('savepoint crumbtrail; '.self::within("select pg_logical_emit_message(false, 'crumbtrail:probe', ''), txid_current_if_assigned()").'; release savepoint crumbtrail');
                self::$canMark = true;
                @touch($can);
            } catch (Throwable $why) {
                self::$canMark = $why->getCode() === '25P02' ? null : false;
                try {
                    $pdo->exec('rollback to savepoint crumbtrail');
                } catch (Throwable) {
                    // It was undone before this, and stays so.
                }
                if ($why->getCode() === '57014') {
                    self::rests($why);   // it took too long: not asked again on every save
                }
            }
        }

        return self::$canMark === true;
    }

    /** On a private copy the rows a job adds get the same numbers in every run too. Empty for anything but a job of a replay. */
    public static function numbered(PDO $to): string
    {
        $job = str_starts_with((string) self::$request, 's.') && str_ends_with((string) self::$request, '.j');

        return $job ? 'set local crumbtrail.request to '.$to->quote((string) self::$request).'; ' : '';
    }

    /** What a job goes by: the id it took along, the recorder's or a command's, and a replay's on a private copy alone. */
    private static function carried(mixed $by): ?string
    {
        $by = is_string($by) ? $by : '';
        $known = preg_match('/^([0-9a-f]{1,16}\.[0-9]{1,20}|t[0-9a-f]{1,16}-[0-9]+\.[^\r\n]{1,200})$/D', $by)
            || (preg_match('/^s\.[0-9]{1,18}$/D', $by) && CrumbtrailIdentity::onCopy());

        return $known ? $by.'.j' : null;
    }

    public static function request(): ?string
    {
        return self::$request;
    }
}

/**
 * The app's Postgres connection, with one change: while a request with an id is served, a single insert, update or
 * delete that the app sends outside a transaction is put in a transaction of its own. It commits or fails exactly as
 * it would alone, and the transaction is what carries the request's id into the change log. The app's own listeners for
 * transactions do not hear of it. Reads are not touched.
 */
final class CrumbtrailConnection extends PostgresConnection
{
    protected function runQueryCallback($query, $bindings, Closure $callback)
    {
        if (CrumbtrailTracing::request() === null || $this->transactions > 0 || $this->pretending() || ! preg_match('/^\s*(insert|update|delete)\s/i', $query) || ! CrumbtrailTracing::mayMark()) {
            return parent::runQueryCallback($query, $bindings, $callback);
        }

        // Inside the framework's own call, so that a lost connection is opened again and an error reads as it always does.
        return parent::runQueryCallback($query, $bindings, function ($query, $bindings) use ($callback) {
            $pdo = $this->getPdo();
            if ($pdo->inTransaction()) {
                return $callback($query, $bindings);   // one that the app began past the framework: its own to end
            }
            try {
                $pdo->exec('begin; '.CrumbtrailTracing::numbered($pdo).CrumbtrailTracing::within(CrumbtrailTracing::marker($pdo)));
            } catch (Throwable $why) {
                self::undone($pdo);   // the save is what matters: without the mark, as the app sent it
                CrumbtrailTracing::rests($why);

                return $callback($query, $bindings);
            }
            try {
                $result = $callback($query, $bindings);
                $pdo->exec('commit');

                return $result;
            } catch (Throwable $why) {
                self::undone($pdo);
                throw $why;
            }
        });
    }

    private static function undone(PDO $pdo): void
    {
        try {
            $pdo->exec('rollback');
        } catch (Throwable) {
            // The connection is gone, and what was under way on it with it.
        }
    }
}
