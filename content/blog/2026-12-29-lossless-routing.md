# Why the router keeps the original messages

A client can send a long reminder followed by a two-word request. Classifying the whole message can make the reminder look like the task. Deleting the reminder loses information the model may need.

LCP uses two views. The router reads the extracted instruction. The normalization result keeps the original messages, including tool calls and client metadata. A separate context list records recognized wrappers and continuations.

That distinction matters when debugging: you can compare what the router classified with what the client actually sent, without reconstructing a message from fragments.
