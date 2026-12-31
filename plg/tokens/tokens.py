import html
from collections.abc import AsyncIterator

from telegram import Update
from telegram.ext import CallbackContext, CommandHandler
from xian_runtime_types.decimal import MAX_LOWER_PRECISION

import constants as con
from graphql_paging import connection_nodes
from logging_setup import error_context
from plugin import TGBFPlugin
from transactions import display_decimals, is_payment_contract


class Tokens(TGBFPlugin):

    async def init(self):
        if not await self.table_exists("tokens"):
            sql = await self.get_resource("create_tokens.sql")
            await self.exec_sql(sql)

        await self.add_handler(CommandHandler(self.handle, self.tokens_callback, block=False))
        await self.add_handler(CommandHandler('token', self.tokens_callback, block=False))

    async def _catalog_contracts(self) -> AsyncIterator[str]:
        query = await self.get_resource("get_all_tokens.gql")
        async for entry in connection_nodes(self.fetch_graphql, query, "allContracts"):
            yield entry["name"]

    @TGBFPlugin.logging()
    @TGBFPlugin.private()
    @TGBFPlugin.send_typing()
    async def tokens_callback(self, update: Update, context: CallbackContext):
        # Don't deal with edited messages
        if not update.message:
            return

        if len(context.args) not in (1, 2):
            await update.message.reply_text(await self.get_info())
            return

        user_id = update.message.from_user.id
        tokens = await self.get_tokens(user_id)
        existing = {row[1] for row in tokens}
        command = context.args[0].lower()
        if len(context.args) == 2:
            text = await self._edit_token(user_id, existing, command, context.args[1].lower())
        elif command == 'list':
            text = self._format_list(tokens)
        elif command in ('add-all', 'add-core'):
            await self._add_group(update.message, user_id, existing, command)
            return
        elif command == 'remove-all':
            sql = await self.get_resource("delete_all_tokens.sql")
            await self.exec_sql(sql, user_id)
            text = f"{con.STARS} All tokens removed!"
        else:
            text = await self.get_info()
        await update.message.reply_text(text)

    @staticmethod
    def _format_list(tokens: list) -> str:
        return "".join(
            f'<code>Ticker  : {html.escape(row[2].upper())}\n'
            f'Contract: {html.escape(row[1])}\n'
            f'Decimals: {row[3]}\n\n</code>'
            for row in tokens
        ) or f'{con.INFO} Your token list is empty. Add a token with <code>/tokens add contract_name</code>'

    async def _group_contracts(self, command: str) -> AsyncIterator[str]:
        if command == 'add-all':
            async for contract in self._catalog_contracts():
                yield contract
        else:
            for contract in self.cfg.get('core_tokens'):
                yield contract

    async def _insert_token(self, xian, user_id: int, contract: str, sql: str) -> bool:
        ticker = await xian.get_state(contract, 'metadata', 'token_symbol')
        if not isinstance(ticker, str) or not ticker:
            return False
        decimals = self.cfg.get('default_decimals')
        result = await self.exec_sql(sql, user_id, contract, ticker.upper(), decimals)
        return result['success']

    async def _add_group(self, message, user_id: int, existing: set[str], command: str):
        all_tokens = command == 'add-all'
        wait = ("Adding all tokens. This will take a while. You will get a message when it's done."
                if all_tokens else "Adding tokens. This will take a while...")
        await message.reply_text(f"{con.WAIT} {wait}")
        sql = await self.get_resource("insert_token.sql")
        xian = await self.get_xian()
        async for contract in self._group_contracts(command):
            if not contract or contract in existing:
                continue
            try:
                if await self._insert_token(xian, user_id, contract, sql):
                    existing.add(contract)
            except Exception as e:
                self.log.bind(**error_context(e), handler='tokens_callback').error('Tokens callback failed')
                await self.notify(e)
                return
        done = f"{con.STARS} All tokens added!" if all_tokens else f"{con.DONE} Added recommended tokens"
        await message.reply_text(done)

    async def _edit_token(self, user_id: int, existing: set[str], command: str, argument: str) -> str:
        if command in ('decimals', 'ticker'):
            return await self._update_display(user_id, existing, command, argument)
        if command not in ('add', 'remove'):
            return await self.get_info()
        if command == 'remove':
            if argument not in existing:
                return f"{con.ERROR} Contract is unknown!"
            await self.exec_sql(await self.get_resource("delete_token.sql"), user_id, argument)
            return f"{con.STARS} Token contract removed!"
        if not is_payment_contract(argument):
            return f"{con.ERROR} Not a valid contract name!"
        if argument in existing:
            return f"{con.ERROR} Contract already added!"
        sql = await self.get_resource("insert_token.sql")
        if not await self._insert_token(await self.get_xian(), user_id, argument, sql):
            return f"{con.ERROR} Unknown contract!"
        return f"{con.STARS} Token contract added!"

    async def _update_display(self, user_id: int, existing: set[str], setting: str, argument: str) -> str:
        contract, separator, value = argument.partition(':')
        if not separator:
            return await self.get_info()
        if contract not in existing:
            return f"{con.ERROR} Contract is unknown!"
        if setting == 'decimals':
            places = display_decimals(value)
            if places is None:
                return f"{con.ERROR} Choose between 0 and {MAX_LOWER_PRECISION} decimal places."
            sql = await self.get_resource("update_decimals.sql")
            await self.exec_sql(sql, places, user_id, contract)
            return f"{con.STARS} Decimals updated!"

        if not value or ':' in value:
            return f"{con.ERROR} Invalid ticker!"
        sql = await self.get_resource("update_ticker.sql")
        await self.exec_sql(sql, value, user_id, contract)
        return f"{con.STARS} Ticker updated!"

    # Check if 'currency' is in the token list and if not, add it
    async def check_and_insert_currency(self, user_id: int):
        sql = await self.get_resource('select_by_contract.sql')
        result = await self.exec_sql(sql, user_id, 'currency')

        if not result['data']:
            decimals = self.cfg.get('default_decimals')
            sql = await self.get_resource('insert_token.sql')
            await self.exec_sql(sql, user_id, 'currency', 'XIAN', decimals)

    # Get all tokens for current user; the native currency is always listed
    async def get_tokens(self, user_id: int) -> list:
        await self.check_and_insert_currency(user_id)
        sql = await self.get_resource("select_tokens.sql")
        tokens = await self.exec_sql(sql, user_id)
        return tokens['data']
