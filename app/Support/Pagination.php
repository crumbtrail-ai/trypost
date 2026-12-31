<?php

declare(strict_types=1);

namespace App\Support;

final class Pagination
{
    /** How many rows a page of any list holds. */
    public static function perPage(): int
    {
        return config()->integer('app.pagination.default');
    }
}
