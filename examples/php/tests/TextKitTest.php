<?php

declare(strict_types=1);

namespace TextKit\Tests;

use PHPUnit\Framework\TestCase;
use TextKit\TextKit;

final class TextKitTest extends TestCase
{
    public function testCollapsesRunsAndTrims(): void
    {
        self::assertSame('Hello World', TextKit::normalizeSpace("  Hello \t  World \n"));
    }

    public function testLeavesCleanTextUnchanged(): void
    {
        self::assertSame('Hello World', TextKit::normalizeSpace('Hello World'));
    }
}
