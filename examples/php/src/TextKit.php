<?php

declare(strict_types=1);

namespace TextKit;

/** Small text helpers. */
final class TextKit
{
    /** Collapse every run of whitespace to one space and trim the ends. */
    public static function normalizeSpace(string $text): string
    {
        return implode(' ', preg_split('/\s+/', trim($text), -1, PREG_SPLIT_NO_EMPTY));
    }
}
