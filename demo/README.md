# Follow a review

Open the [demo](https://1235357.github.io/debate-engine/) and choose **One unreadable**. Two calls still count, yet the judge has just one proposal in this example. Choose **Two timeouts**. A’s comment is unchanged. The judge now has too few calls to proceed. The illustration runs locally. [Reopen the unreadable reply](https://1235357.github.io/debate-engine/?reply=unreadable#replay) to trace B’s call again. The link saves only the example choice.

## What does the menu send?

Keep the Python text in place and open **Preview the request**. Switch between **Code review** and **Let the service choose**. The first sends `content` and `task_type` to `/api/quick-critique`. The second sends a user message and requested model to `/api/chat`. The server chooses the task in that case. Check the returned task, comments and stop reason together.

**Run review** sends your text to a hosted service. Use a public example. A connection check only reads the health endpoint. A new request, an edit or an error clears the previous result.

[How the old menu lost the task](https://1235357.github.io/agent-delivery-handbook/notes/blog-debate-engine.html#which-review-ran) · [Case study](https://1235357.github.io/projects/debate-engine.html) · [Portfolio](https://1235357.github.io/)

## Run the checks

From the repository root with the Python development dependencies installed, run the following commands. The browser logic uses a simulated network. The API test stops at the engine boundary.

```sh
npm install --no-save --ignore-scripts --no-package-lock jsdom@26.1.0
node --test tests/demo.test.cjs
python -m pytest tests/test_demo_contract.py -q
```
